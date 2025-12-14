import pandas as pd
import numpy as np
from datetime import datetime, timedelta

# Настройки
np.random.seed(42)  # для воспроизводимости
start_date = datetime(2025, 1, 1)
sim_days = 365

order_id = 1
records = []

for day in range(sim_days):
    n_orders = np.random.randint(1, 4)  # от 1 до 3 заказов в день
    for _ in range(n_orders):
        # случайное время в пределах дня
        hours_in_day = np.random.uniform(0, 24)
        timestamp = start_date + timedelta(days=day, hours=hours_in_day)
        
        # случайный SKU
        sku = np.random.choice(['A', 'B', 'C'], p=[0.5, 0.3, 0.2])
        
        # случайное количество
        qty = np.random.choice([1, 2, 3, 5, 10], p=[0.6, 0.15, 0.15, 0.06, 0.04])
        
        records.append({
            'order_id': order_id,
            'timestamp': timestamp,
            'sku': sku,
            'qty': qty
        })
        order_id += 1

# Создание DataFrame
df = pd.DataFrame(records)

# Сохранение в CSV
df.to_csv('orders.csv', index=False)
print("Файл orders.csv успешно создан!")
print("Первые 5 строк:")
print(df.head())