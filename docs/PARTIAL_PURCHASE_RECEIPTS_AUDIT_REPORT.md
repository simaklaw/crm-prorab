# Отчёт: независимый аудит частичных приёмок закупок

**Дата:** 31.12.2026  
**База:** `main` @ `d40639f2e1aa903d4a80da7f91bd9262fa68e312`  
**Задание:** `docs/GROK_PARTIAL_PURCHASE_RECEIPTS_AUDIT.md`  
**Ветка с регрессией:** `audit/partial-purchase-receipts`

## Краткий вывод

**Подтверждённых дефектов production-кода не найдено.**

Критичность рисков по контуру после проверки:

| Область | Уровень | Комментарий |
|---|---|---|
| Переприёмка сверх остатка | low | Остаток и статус заявки режут запрос; гонка двух приёмок на один остаток даёт ровно одну успех |
| Идемпотентность `request_id` | low | Повтор с тем же fingerprint идемпотентен; другой payload → 409 |
| Транспорт / allocate | low | Один раз, сумма allocations = transport; после issue — 409 без частичных allocations |
| Цена / cost ledger | low | Каждая приёмка хранит свой snapshot; analytics/supplier history читают `purchase_receipts`, не last-write line |
| `actual_price_kop` на строке | medium (продукт) | Перезаписывается ценой последней приёмки; это не искажает ledger/analytics, но UI строки показывает только last price |
| Межпроцессная конкуренция | n/a | Внутри одного серверного процесса — `_write_lock` + `BEGIN IMMEDIATE`; межпроцессная проверка не утверждалась |

## Проверенный путь

1. `POST /api/purchase-requests/{id}/receive` → `receive_purchase_line` (`server.py` ~9190–9311)
2. В транзакции: idempotency → статус → archived → line/remaining → material → delivery open/create → `stock_moves` (`request_id=purchase-…`) → `stock_cost_events` receipt → update line + request status → `purchase_receipts` → history
3. `POST /api/purchase-deliveries/{id}/allocate` → `allocate_purchase_delivery` (`server.py` ~9313–9415)
4. Weights по стоимости приёмок, largest-remainder по копейкам, запрет после `out`/`transfer` с `created_at >= receipt.created_at`, freight_adjustment в cost ledger

## Фактически найденное тестовое покрытие в `main`

В PR этой ветки добавлен только настоящий отчёт; отдельного нового регрессионного теста в diff нет. Поэтому перечисленное ниже — существующее покрытие проекта, а не новый тест из данного PR.

1. `test_purchase_receipt_reservation_return_and_m29_actual_usage_chain` (`tests/test_v5.py`): две частичные приёмки 6 + 4 до полного количества, одна запись доставки, однократное распределение транспортных расходов, складской остаток, резервирование, выдача, возврат и проверка, что М-29 не создаёт повторного складского списания.
2. `test_stock_purchase_cost_rounds_each_receipt_separately` (`tests/test_v5.py`): округление стоимости отдельных приходных движений.
3. Существующие складские тесты отдельно покрывают идемпотентность и конкуренцию выдач/возвратов/резервов/перемещений (см. соответствующие тесты `tests/test_stock_transfers.py`).

**Не подтверждено отдельным найденным тестом:** полный набор сценариев `request_id`/payload mismatch именно для `receive`, конкурентное превышение количества двумя `receive`, повтор `allocate` с изменённой суммой и все перечисленные отрицательные сценарии. Эти пункты остаются выводами статического аудита, пока не закреплены отдельными тестами.

## Гипотезы / не дефекты

1. **`purchase_request_lines.actual_price_kop` = last receipt price** — осознанное упрощение карточки строки. Источник истины для денег: `purchase_receipts` + `stock_moves` + `stock_cost_events`. Менять семантику без продуктового решения не следует.
2. **Сравнение `created_at >= receipt.created_at` при allocate** — при одинаковой секунде ISO может заблокировать allocate, если issue попал в ту же секунду. На практике issue после receive в том же процессе получает более поздний `now_iso()`; отдельного бага с данными не воспроизведено.
3. **Межпроцессная гонка** (два OS-процесса без общего `_write_lock`) не проверялась по правилам задания.

## Что не менялось

- Production-код `server.py` / схема / финансы не трогались.
- Раздел 6 / D3/D4 / GUID-контракты не затрагивались.
- Существующие тесты не ослаблялись.

## Рекомендации владельцу

1. Принять PR с регрессионным тестом как фиксацию матрицы аудита.
2. При желании уточнить UX: показывать на строке заявки weighted average или список цен приёмок вместо одного `actual_price_kop`.
3. При нагрузке с несколькими worker-процессами отдельно оценить SQLite writer-сериализацию без in-process lock.
