import simpy
import random
import math
import pandas as pd
import numpy as np
from collections import deque
from datetime import datetime, timedelta

import streamlit as st

# =============================================================================
#  ПАРАМЕТРЫ ИЗ УСЛОВИЯ ЗАДАЧИ (НЕ МЕНЯЕМ)
# =============================================================================

RND = 42
SKUS = ['A', 'B', 'C']
container_size = 60   # единиц в контейнере

# Стоимости (доллары за контейнер)
unit_cost_unpacked = {
    'A': 1500.0,
    'B': 2050.0,
    'C': 975.0
}
unit_cost_packed = {
    'A': 4500.0,
    'B': 6150.0,
    'C': 2925.0
}
order_cost_supplier = {
    'A': 4000.0,
    'B': 3000.0 ,
    'C': 6500.0 
}

# Время тест/упаковки на плату (сек) -> часы
test_sec = {'A': 20, 'B': 22, 'C': 24}
pack_sec = {'A': 20, 'B': 24, 'C': 30}
test_time_hr = {sku: test_sec[sku] / 3600.0 for sku in SKUS}
pack_time_hr = {sku: pack_sec[sku] / 3600.0 for sku in SKUS}

# Lead time (дни) -> часы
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

# 210 000 руб в неделю за 3 операторов ≈ 2470$ (допустим)
pack_and_ship_week_cost_total = 2470.0  # для 3 упаковщиков


# =============================================================================
#  КЛАСС СКЛАДА
# =============================================================================

class Warehouse:
    def __init__(self, env, n_packers=3, verbose=False):
        self.env = env
        self.n_packers = n_packers
        self.verbose = verbose

        # Запасы в контейнерах
        self.unpacked = {sku: 0 for sku in SKUS}   # неупакованные контейнеры
        self.packed   = {sku: 0 for sku in SKUS}   # упакованные контейнеры
        self.outstanding_containers = {sku: 0 for sku in SKUS}  # в пути

        # Очередь клиентских заказов
        self.pending_orders = deque()

        # Линия тест/упаковки
        self.line_queue = deque()
        self.line_busy = False
        self.last_line_sku = None
        self.buffer_count = 0   # буфер между тестом и упаковкой (макс 5 плат)

        # Метрики
        self.metrics = {
            'holding_integral_unpacked': {sku: 0.0 for sku in SKUS},
            'holding_integral_packed':   {sku: 0.0 for sku in SKUS},
            'last_hold_update': 0.0,
            'ordering_cost': 0.0,
            'orders_placed': 0,
            'penalties': 0.0,
            'late_count': 0,
            'processed_containers': 0,
            'orders_fulfilled': 0,
            'orders_arrived': 0,
        }

        # История для графиков
        self.history = {
            'time': [],
            'unpacked_A': [],
            'unpacked_B': [],
            'unpacked_C': [],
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

    # --- учёт стоимости хранения ---
    def update_holding(self):
        t = self.env.now
        dt = t - self.metrics['last_hold_update']
        if dt <= 0:
            return
        for sku in SKUS:
            self.metrics['holding_integral_unpacked'][sku] += (
                self.unpacked[sku] * unit_cost_unpacked[sku] * dt
            )
            self.metrics['holding_integral_packed'][sku] += (
                self.packed[sku] * unit_cost_packed[sku] * dt
            )
        self.metrics['last_hold_update'] = t

    # --- снимок состояния для истории ---
    def record_state(self):
        self.history['time'].append(self.env.now)

        self.history['unpacked_A'].append(self.unpacked['A'])
        self.history['unpacked_B'].append(self.unpacked['B'])
        self.history['unpacked_C'].append(self.unpacked['C'])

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
        self.metrics['ordering_cost'] += order_cost_supplier[sku] * n_containers
        self.log(
            f"{self.env.now:.1f}ч: Заказ {n_containers} контейнеров SKU {sku}, "
            f"прибытие через {lt:.2f}ч"
        )
        self.env.process(self.arrival_proc(arrival, sku, n_containers))

    # --- поступление от поставщика ---
    def arrival_proc(self, arrival_time, sku, n_containers):
        yield self.env.timeout(max(0.0, arrival_time - self.env.now))
        self.unpacked[sku] += n_containers
        self.outstanding_containers[sku] = max(
            0, self.outstanding_containers[sku] - n_containers
        )
        self.log(
            f"{self.env.now:.1f}ч: Поступило {n_containers} контейнеров SKU {sku}, "
            f"на складе unpacked={self.unpacked[sku]}"
        )

        # важно зафиксировать момент, когда запас реально есть
        self.record_state()

        # сразу двигаем контейнеры на линию (как будто оператор сразу их ставит)
        while self.unpacked[sku] > 0:
            self.try_move_container_to_line(sku)

        self.record_state()

    # --- отправить контейнер на линию ---
    def try_move_container_to_line(self, sku):
        if self.unpacked[sku] > 0:
            self.unpacked[sku] -= 1
            cid = f"{sku}_{int(self.env.now)}"
            self.line_queue.append((sku, cid))
            self.log(f"{self.env.now:.1f}ч: Контейнер {cid} SKU {sku} поставлен на линию")
            if not self.line_busy:
                self.line_busy = True
                self.env.process(self.pack_line_process())

    # --- процесс линии тест/упаковки ---
    def pack_line_process(self):
        while self.line_queue:
            sku, cid = self.line_queue.popleft()

            # переналадка
            if self.last_line_sku != sku:
                if self.last_line_sku is not None:
                    # 30 минут
                    yield self.env.timeout(0.5)
                    self.log(f"{self.env.now:.1f}ч: Переналадка линии на SKU {sku}")
                self.last_line_sku = sku

            # обработка контейнера: 60 плат
            for _ in range(container_size):
                # буфер на 5 плат
                while self.buffer_count >= 5:
                    yield self.env.timeout(0.01)

                # тест
                yield self.env.timeout(test_time_hr[sku])
                self.buffer_count += 1

                # упаковка
                yield self.env.timeout(pack_time_hr[sku])
                self.buffer_count -= 1

            # контейнер готов
            self.packed[sku] += 1
            self.metrics['processed_containers'] += 1
            self.log(
                f"{self.env.now:.1f}ч: Контейнер {cid} SKU {sku} упакован, "
                f"всего packed={self.packed[sku]}"
            )
            self.record_state()

        self.line_busy = False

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

            # здесь можно было бы явно моделировать время работы упаковщика:
            # fixed + per_unit, но для простоты считаем, что bottleneck — линия.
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
    Упрощённо: следим только за общим уровнем контейнеров (unpacked+packed+в пути)
    и при падении ниже min_threshold делаем заказ у поставщика.
    """
    while True:
        ware.update_holding()
        for sku in SKUS:
            policy = reorder_policy['unpacked'][sku]
            min_threshold = policy['min_threshold']
            order_containers = policy['order_containers']
            max_inventory = policy['max_inventory']

            total_containers = (
                ware.unpacked[sku] +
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


def run_sim(orders_df, sim_days=120, reorder_policy=None,
            n_packers=3, verbose=False):
    sim_hours = sim_days * 24.0
    env = simpy.Environment()
    ware = Warehouse(env, n_packers=n_packers, verbose=verbose)

    # политика пополнения, если не передали
    if reorder_policy is None:
        reorder_policy = {
            'unpacked': {
                sku: {
                    'min_threshold': 2,      # точка перезаказа (контейнеры)
                    'order_containers': 2,   # сколько контейнеров заказывать
                    'max_inventory': 10      # максимум контейнеров в системе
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

    # стоимость хранения
    holding_cost = sum(
        ware.metrics['holding_integral_unpacked'][sku] * holding_rate_per_hour +
        ware.metrics['holding_integral_packed'][sku]   * holding_rate_per_hour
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
        'processed_containers': ware.metrics['processed_containers'],
        'orders_fulfilled': ware.metrics['orders_fulfilled'],
        'orders_arrived': ware.metrics['orders_arrived'],
        'late_count': ware.metrics['late_count'],
        'ending_unpacked': ware.unpacked.copy(),
        'ending_packed': ware.packed.copy()
    }

    history_df = pd.DataFrame(ware.history)

    return ware, results, history_df


# =============================================================================
#  ЗАГРУЗКА / ГЕНЕРАЦИЯ ЗАКАЗОВ
# =============================================================================

def generate_orders_1_to_10_per_day(sim_days=120, start_date=None):
    """
    Генерация заказов: 1–10 заказов в день, 120 дней.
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
#  STREAMLIT ИНТЕРФЕЙС
# =============================================================================

def main():
    st.title("SimHouse — модель склада видеокарт")
    st.markdown(
        "Имитационная модель склада, который обслуживает интернет-продажи видеокарт "
        "(SimPy + Streamlit)."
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

    st.sidebar.markdown("### Политика пополнения (общее, для всех SKU)")
    min_threshold = st.sidebar.number_input(
        "Reorder point (контейнеров в системе)",
        min_value=0, max_value=50, value=5, step=1
    )
    order_containers = st.sidebar.number_input(
        "Размер поставки от поставщика (контейнеров)",
        min_value=1, max_value=50, value=2, step=1
    )
    max_inventory = st.sidebar.number_input(
        "Макс. контейнеров в системе (unpacked+packed+в пути)",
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
            'unpacked': {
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
        col5.metric("Обработано контейнеров", f"{results['processed_containers']}")
        col6.metric("Выполнено заказов", f"{results['orders_fulfilled']}")
        col7.metric("Просроченных заказов", f"{results['late_count']}")

        service_level = (
            results['orders_fulfilled'] / results['orders_arrived']
            if results['orders_arrived'] > 0 else 0
        )
        st.metric("Уровень сервиса (по выполненным заказам)",
                  f"{service_level*100:.1f} %")

        st.markdown("**Конечные запасы (контейнеры):**")
        st.write("Unpacked:", results['ending_unpacked'])
        st.write("Packed:", results['ending_packed'])

        # ----------------- ГРАФИКИ ДИНАМИКИ -----------------
        history_df = history_df.sort_values("time").reset_index(drop=True)

        st.subheader("Динамика запасов")

        inv_unpacked_cols = ['unpacked_A', 'unpacked_B', 'unpacked_C']
        inv_packed_cols   = ['packed_A', 'packed_B', 'packed_C']

        st.markdown("**Unpacked (неупакованные контейнеры, по SKU):**")
        st.line_chart(
            history_df.set_index("time")[inv_unpacked_cols],
            height=300
        )

        st.markdown("**Packed (упакованные контейнеры, по SKU):**")
        st.line_chart(
            history_df.set_index("time")[inv_packed_cols],
            height=300
        )

        # ----------------- ЗАКАЗЫ -----------------
        st.subheader("Заказы и выполнение")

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
            "**Штрафы, приведённые к 'штучному' числу заказов** "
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