# Отчёт: независимый аудит частичных приёмок закупок

**Дата:** 31.12.2026  
**База:** `main` @ `4d427b507706480fb099b368609007a17fc1e8d6`  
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

## Подтверждённые инварианты (регрессионный тест)

Тест `test_partial_purchase_receipts_quantity_idempotency_and_transport_edges` в `tests/test_v5.py`:

- две частичные приёмки до точного количества; статус `partially_received` → `received`
- после `received` повторная приёмка → 409
- точный повтор `request_id` → 200 idempotent, тот же `stock_move_id`
- тот же `request_id` с другим qty → 409
- перебор остатка на 0.001 → 400
- concurrent два receive на один остаток → один 201, второй 400 или 409; `received_milli` не превышает заказ
- allocate 10.00 ₽ один раз; повтор той же суммы идемпотентен; другая сумма → 409
- allocate после `out` по материалу приёмки → 409; allocations и freight events не появляются
- две цены на одной строке: receipts хранят 50.00 и 55.00; `actual_price_kop` линии = 55.00 (last write)
- zero/negative qty/price, missing request, foreman → 400/404/403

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
