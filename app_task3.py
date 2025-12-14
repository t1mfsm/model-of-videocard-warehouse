import simpy
import random
import math
import pandas as pd
import numpy as np
from collections import deque
from datetime import datetime, timedelta

import streamlit as st

# =============================================================================
#  ПАРАМЕТРЫ ИЗ УСЛОВИЯ ЗАДАЧИ (СЦЕНАРИЙ 2: ПОСТАВЩИК УЖЕ УПАКОВЫВАЕТ ПЛАТЫ)
# =============================================================================

RND = 42
SKUS = ['A', 'B', 'C']
container_size = 24   # единиц в контейнере

# Стоимости (доллары за контейнер)
# ВНИМАНИЕ: здесь считаем, что числа — уже стоимость КОНТЕЙНЕРА, без *60.
unit_cost_unpacked = {  # фактически в этом сценарии не используются, но оставляем для совместимости
    'A': 1500.0,
    'B': 2050.0,
    'C': 975.0
}
unit_cost_packed = {
    'A': 4500.0,
    'B': 6150.0,
    'C': 2925.0
}

# Фиксированная стоимость заказа у поставщика (НЕ умножаем на 60!)
order_cost_supplier = {
    'A': 4000.0,
    'B': 3000.0,
    'C': 6500.0
}

# Время тест/упаковки из базового задания — в этом сценарии не используется,
# но оставляем для совместимости с описанием.
test_sec = {'A': 20, 'B': 22, 'C': 24}
pack_sec = {'A': 20, 'B': 24, 'C': 30}
test_time_hr = {sku: test_sec[sku] / 3600.0 for sku in SKUS}
pack_time_hr = {sku: pack_sec[sku] / 3600.0 for sku in SKUS}

# Lead time (дни) -> часы — "поставки которые изначальные были"
lead_time_days = {'A': (1, 5), 'B': (8, 16), 'C': (3, 9)}


def draw_leadtime_hours(sku):
    a, b = lead_time_days[sku]
    return random.uniform(a, b) * 24.0


# Стоимость хранения
holding_rate_annual = 0.12  # 12% годовых
HOURS_PER_YEAR = 365 * 24
holding_rate_per_hour = holding_rate_annual / HOURS_PER_YEAR

# Штраф за позднее выполнение
late_threshold_hours = 6.0
late_penalty_per_order = 120.0  # ~10000 руб

# Упаковщики (pack-and-ship)
packer_fixed_sec = 120.0
packer_per_unit_sec = 30.0
packer_fixed_hr = packer_fixed_sec / 3600.0
packer_per_unit_hr = packer_per_unit_sec / 3600.0

# 210 000 руб в неделю за 3 операторов ≈ 2470$ (допущение)
pack_and_ship_week_cost_total = 2470.0  # для 3 упаковщиков


# =============================================================================
#  КЛАСС СКЛАДА ДЛЯ СЦЕНАРИЯ 2 (ПОСТАВЩИК УЖЕ УПАКОВЫВАЕТ)
# =============================================================================

class Warehouse:
    def __init__(self, env, n_packers=3, verbose=False):
        self.env = env
        self.n_packers = n_packers
        self.verbose = verbose

        # В этом сценарии приходят уже упакованные контейнеры:
        # будем учитывать только packed и outstanding.
        self.packed = {sku: 0 for sku in SKUS}   # упакованные контейнеры на складе
        self.outstanding_containers = {sku: 0 for sku in SKUS}  # в пути от поставщика

        # Очередь клиентских заказов
        self.pending_orders = deque()

        # Метрики
        self.metrics = {
            'holding_integral_packed': {sku: 0.0 for sku in SKUS},
            'last_hold_update': 0.0,
            'ordering_cost': 0.0,
            'orders_placed': 0,
            'penalties': 0.0,
            'late_count': 0,
            'containers_received': 0,
            'orders_fulfilled': 0,
            'orders_arrived': 0,
        }

        # История для графиков
        self.history = {
            'time': [],
            'packed_A': [],
            'packed_B': [],
            'packed_C': [],
            'outstanding_A': [],
            'outstanding_B': [],
            'outstanding_C': [],
            'pending_orders': [],
            'orders_fulfilled': [],
            'orders_arrived': [],
            'late_count': [],
            'penalties': [],
        }

        # стартовый снимок
        self.record_state()

    def log(self, msg):
        if self.verbose:
            print(msg)

    # --- учёт стоимости хранения (только упакованные) ---
    def update_holding(self):
        t = self.env.now
        dt = t - self.metrics['last_hold_update']
        if dt <= 0:
            return
        for sku in SKUS:
            self.metrics['holding_integral_packed'][sku] += (
                self.packed[sku] * unit_cost_packed[sku] * dt
            )
        self.metrics['last_hold_update'] = t

    # --- снимок состояния для истории ---
    def record_state(self):
        self.history['time'].append(self.env.now)

        self.history['packed_A'].append(self.packed['A'])
        self.history['packed_B'].append(self.packed['B'])
        self.history['packed_C'].append(self.packed['C'])

        self.history['outstanding_A'].append(self.outstanding_containers['A'])
        self.history['outstanding_B'].append(self.outstanding_containers['B'])
        self.history['outstanding_C'].append(self.outstanding_containers['C'])

        self.history['pending_orders'].append(len(self.pending_orders))
        self.history['orders_fulfilled'].append(self.metrics['orders_fulfilled'])
        self.history['orders_arrived'].append(self.metrics['orders_arrived'])
        self.history['late_count'].append(self.metrics['late_count'])
        self.history['penalties'].append(self.metrics['penalties'])

    # --- заказ поставщику ---
    def place_supplier_order_containers(self, sku, n_containers):
        if n_containers <= 0:
            return
        self.outstanding_containers[sku] += n_containers
        lt = draw_leadtime_hours(sku)
        arrival = self.env.now + lt
        self.metrics['orders_placed'] += 1
        self.metrics['ordering_cost'] += order_cost_supplier[sku]
        self.log(
            f"{self.env.now:.1f}ч: Заказ у поставщика SKU {sku}, "
            f"{n_containers} контейнеров, прибытие через {lt:.2f}ч"
        )
        self.env.process(self.arrival_proc(arrival, sku, n_containers))

    # --- поступление от поставщика (уже упакованные контейнеры) ---
    def arrival_proc(self, arrival_time, sku, n_containers):
        yield self.env.timeout(max(0.0, arrival_time - self.env.now))
        self.packed[sku] += n_containers
        self.outstanding_containers[sku] = max(
            0, self.outstanding_containers[sku] - n_containers
        )
        self.metrics['containers_received'] += n_containers
        self.log(
            f"{self.env.now:.1f}ч: Пришло {n_containers} упакованных контейнеров SKU {sku}, "
            f"packed={self.packed[sku]}"
        )
        self.record_state()

    # --- попытка выполнить заказы ---
    def try_fulfill_pending_orders(self):
        to_remove = []
        for order in list(self.pending_orders):
            sku = order['sku']
            qty_units = order['qty']
            qty_containers = math.ceil(qty_units / container_size)

            if self.packed[sku] >= qty_containers:
                self.packed[sku] -= qty_containers
                order['served_time'] = self.env.now
                order['fulfilled'] = True
                delay = self.env.now - order['arrival_time']
                if delay > late_threshold_hours:
                    self.metrics['penalties'] += late_penalty_per_order
                    self.metrics['late_count'] += 1
                self.metrics['orders_fulfilled'] += 1
                self.log(
                    f"{self.env.now:.1f}ч: Заказ {order['id']} выполнен "
                    f"(задержка {delay:.2f}ч)"
                )
                to_remove.append(order)

        for order in to_remove:
            self.pending_orders.remove(order)

        if to_remove:
            self.record_state()

    # --- процесс упаковщика (pack-and-ship) ---
    def packer_process(self):
        while True:
            if not self.pending_orders:
                yield self.env.timeout(0.1)
                continue

            # Здесь можно было бы моделировать время комплектации:
            # fixed + per_unit, но сейчас мы считаем трудозатраты агрегированно.
            self.try_fulfill_pending_orders()
            yield self.env.timeout(0.5)


# =============================================================================
#  ПРОЦЕССЫ SIMPY
# =============================================================================

def orders_arrival_process(env, ware: Warehouse, orders_df):
    orders_df = orders_df.sort_values('time_hours').reset_index(drop=True)
    for _, row in orders_df.iterrows():
        yield env.timeout(max(0.0, row['time_hours'] - env.now))
        order = {
            'id': int(row.get('order_id', -1)),
            'arrival_time': env.now,
            'sku': row['sku'],
            'qty': int(row['qty']),
            'served_time': None,
            'fulfilled': False
        }
        ware.pending_orders.append(order)
        ware.metrics['orders_arrived'] += 1
        ware.log(
            f"{env.now:.1f}ч: Поступил заказ {order['id']} SKU {order['sku']} "
            f"qty={order['qty']}"
        )
        ware.record_state()


def periodic_inventory_monitor(env, ware: Warehouse, reorder_policy):
    """
    Следим за уровнем упакованных контейнеров (packed + в пути)
    и при падении ниже min_threshold делаем заказ поставщику.
    """
    while True:
        ware.update_holding()
        for sku in SKUS:
            policy = reorder_policy['packed'][sku]
            min_threshold = policy['min_threshold']
            order_containers = policy['order_containers']
            max_inventory = policy['max_inventory']

            total_containers = (
                ware.packed[sku] +
                ware.outstanding_containers[sku]
            )

            if total_containers < min_threshold:
                needed = min(order_containers, max_inventory - total_containers)
                if needed > 0:
                    ware.place_supplier_order_containers(sku, needed)

        # фиксация состояния каждый час
        ware.record_state()
        yield env.timeout(1.0)


def run_sim(orders_df, sim_days=60, reorder_policy=None,
            n_packers=3, verbose=False):
    sim_hours = sim_days * 24.0
    env = simpy.Environment()
    ware = Warehouse(env, n_packers=n_packers, verbose=verbose)

    # политика пополнения, если не передали
    if reorder_policy is None:
        reorder_policy = {
            'packed': {
                sku: {
                    'min_threshold': 5,      # ROP по умолчанию
                    'order_containers': 2,   # заказываем по 2 контейнера
                    'max_inventory': 25      # максимум контейнеров
                } for sku in SKUS
            }
        }

    env.process(orders_arrival_process(env, ware, orders_df))
    env.process(periodic_inventory_monitor(env, ware, reorder_policy))

    # упаковщики
    for _ in range(n_packers):
        env.process(ware.packer_process())

    env.run(until=sim_hours)
    ware.update_holding()
    ware.record_state()

    # стоимость хранения (только упакованные контейнеры)
    holding_cost = sum(
        ware.metrics['holding_integral_packed'][sku] * holding_rate_per_hour
        for sku in SKUS
    )

    # трудозатраты упаковки (пропорционально числу упаковщиков)
    weeks = sim_days / 7.0
    labour_cost = pack_and_ship_week_cost_total * (n_packers / 3.0) * weeks

    results = {
        'holding_cost': holding_cost,
        'ordering_cost': ware.metrics['ordering_cost'],
        'penalties': ware.metrics['penalties'],
        'labour_cost': labour_cost,
        'containers_received': ware.metrics['containers_received'],
        'orders_fulfilled': ware.metrics['orders_fulfilled'],
        'orders_arrived': ware.metrics['orders_arrived'],
        'late_count': ware.metrics['late_count'],
        'ending_packed': ware.packed.copy()
    }

    history_df = pd.DataFrame(ware.history)

    return ware, results, history_df


# =============================================================================
#  ЗАГРУЗКА / ГЕНЕРАЦИЯ ЗАКАЗОВ
# =============================================================================

def generate_orders_1_to_10_per_day(sim_days=60, start_date=None):
    """
    Генерация заказов: 1–10 заказов в день.
    """
    if start_date is None:
        start_date = datetime(2025, 1, 1)

    rng = np.random.RandomState(RND)
    order_rows = []
    order_id = 1

    for day in range(sim_days):
        n_orders = rng.randint(1, 11)  # 1–10 заказов
        day_start = start_date + timedelta(days=day)

        # случайные времена в течение дня
        times = np.sort(rng.uniform(0, 24, n_orders))

        for t in times:
            ts = day_start + timedelta(hours=float(t))
            sku = rng.choice(SKUS, p=[0.5, 0.3, 0.2])
            qty = rng.choice(
                [1, 2, 3, 5, 10],
                p=[0.6, 0.15, 0.15, 0.06, 0.04]
            )
            order_rows.append([order_id, ts, sku, qty])
            order_id += 1

    df = pd.DataFrame(order_rows, columns=["order_id", "timestamp", "sku", "qty"])
    start = df['timestamp'].min()
    df['time_hours'] = (df['timestamp'] - start).dt.total_seconds() / 3600.0
    df = df.sort_values('time_hours').reset_index(drop=True)
    return df


def load_orders_from_csv(uploaded_file):
    df = pd.read_csv(uploaded_file, parse_dates=['timestamp'])
    start = df['timestamp'].min()
    df['time_hours'] = (df['timestamp'] - start).dt.total_seconds() / 3600.0
    df = df.sort_values('time_hours').reset_index(drop=True)
    return df


# =============================================================================
#  STREAMLIT ИНТЕРФЕЙС (СЦЕНАРИЙ 2)
# =============================================================================

def main():
    st.title("SimHouse — сценарий 2: поставщик поставляет уже УПАКОВАННЫЕ платы")
    st.markdown(
        "В этом сценарии тестирование и упаковка выполняется у поставщика. "
        "На склад SimHouse приезжают уже упакованные контейнеры (по 60 плат), "
        "и склад управляет только запасом упакованных контейнеров и отгрузкой заказов."
    )

    st.sidebar.header("Параметры моделирования")

    sim_days = st.sidebar.slider(
        "Длительность моделирования (дни)",
        min_value=30, max_value=365, value=60, step=10
    )
    n_packers = st.sidebar.slider(
        "Количество упаковщиков (Pack-and-Ship)",
        min_value=1, max_value=6, value=3, step=1
    )

    st.sidebar.markdown("### Политика пополнения (для упакованных контейнеров)")
    min_threshold = st.sidebar.number_input(
        "Reorder point (контейнеров в системе)",
        min_value=0, max_value=50, value=5, step=1
    )
    order_containers = st.sidebar.number_input(
        "Размер поставки от поставщика (контейнеров)",
        min_value=1, max_value=50, value=2, step=1
    )
    max_inventory = st.sidebar.number_input(
        "Макс. контейнеров в системе (packed+в пути)",
        min_value=1, max_value=200, value=25, step=1
    )

    verbose = st.sidebar.checkbox("Печатать лог в консоль (verbose)", value=False)

    st.markdown("### Источник заказов")

    uploaded_file = st.file_uploader(
        "Загрузите CSV с заказами (order_id, timestamp, sku, qty). "
        "Если не загружать, будет сгенерировано 1–10 заказов в день.",
        type=["csv"]
    )

    if uploaded_file is not None:
        orders_df = load_orders_from_csv(uploaded_file)
        st.success(f"Загружено заказов: {len(orders_df)}")
    else:
        st.info("CSV не загружен — будут сгенерированы заказы: 1–10 в день.")
        orders_df = generate_orders_1_to_10_per_day(sim_days=sim_days)
        st.write(f"Сгенерировано заказов: {len(orders_df)}")

    if st.button("Запустить моделирование"):
        reorder_policy = {
            'packed': {
                sku: {
                    'min_threshold': min_threshold,
                    'order_containers': order_containers,
                    'max_inventory': max_inventory
                } for sku in SKUS
            }
        }

        with st.spinner("Моделирование выполняется..."):
            _, results, history_df = run_sim(
                orders_df,
                sim_days=sim_days,
                reorder_policy=reorder_policy,
                n_packers=n_packers,
                verbose=verbose
            )

        st.success("Моделирование завершено.")

        # ----------------- ИТОГОВЫЕ ПОКАЗАТЕЛИ -----------------
        st.subheader("Итоговые показатели")

        col1, col2, col3, col4 = st.columns(4)
        col1.metric("Стоимость хранения", f"{results['holding_cost']:.0f} $")
        col2.metric("Стоимость заказов у поставщиков", f"{results['ordering_cost']:.0f} $")
        col3.metric("Штрафы за просрочку", f"{results['penalties']:.0f} $")
        col4.metric("Трудозатраты упаковки", f"{results['labour_cost']:.0f} $")

        col5, col6, col7 = st.columns(3)
        col5.metric("Получено контейнеров", f"{results['containers_received']}")
        col6.metric("Выполнено заказов", f"{results['orders_fulfilled']}")
        col7.metric("Просроченных заказов", f"{results['late_count']}")

        service_level = (
            results['orders_fulfilled'] / results['orders_arrived']
            if results['orders_arrived'] > 0 else 0
        )
        st.metric("Уровень сервиса (по выполненным заказам)",
                  f"{service_level*100:.1f} %")

        st.markdown("**Конечные запасы (упакованные контейнеры):**")
        st.write("Packed:", results['ending_packed'])

        # ----------------- ГРАФИКИ ДИНАМИКИ -----------------
        history_df = history_df.sort_values("time").reset_index(drop=True)

        st.subheader("Динамика запасов упакованных контейнеров (по SKU)")

        inv_packed_cols = ['packed_A', 'packed_B', 'packed_C']

        st.line_chart(
            history_df.set_index("time")[inv_packed_cols],
            height=300
        )

        st.subheader("Поставки и заказы")

        st.markdown("**Контейнеры в пути (outstanding):**")
        st.line_chart(
            history_df.set_index("time")[['outstanding_A', 'outstanding_B', 'outstanding_C']],
            height=250
        )

        st.markdown("**Размер очереди заказов (pending_orders):**")
        st.line_chart(
            history_df.set_index("time")[['pending_orders']],
            height=250
        )

        st.markdown("**Кумулятивно: сколько заказов пришло и сколько выполнено:**")
        st.line_chart(
            history_df.set_index("time")[['orders_arrived', 'orders_fulfilled']],
            height=250
        )

        # ----------------- ПРОСРОЧКИ И ШТРАФЫ -----------------
        st.subheader("Просроченные заказы и штрафы")

        history_df['penalties_in_orders'] = (
            history_df['penalties'] / late_penalty_per_order
        )

        st.markdown("**Число просроченных заказов (накопительно):**")
        st.line_chart(
            history_df.set_index("time")[['late_count']],
            height=250
        )

        st.markdown(
            "**Штрафы, приведённые к числу заказов** "
            "(penalties / штраф_за_1 заказ):"
        )
        st.line_chart(
            history_df.set_index("time")[['penalties_in_orders']],
            height=250
        )

        # ----------------- СЫРЫЕ ДАННЫЕ -----------------
        st.subheader("История состояний (для анализа/экспорта)")
        st.dataframe(history_df)


if __name__ == "__main__":
    main()