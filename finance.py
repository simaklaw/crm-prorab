"""Чистые денежные расчёты и форматирование для CRM «Прораб».

Модуль не зависит от HTTP, SQLite или состояния приложения. Денежные значения
принимаются и возвращаются в целых копейках; количество — в тысячных долях.
"""


def calculate_line_amount_kop(qty_milli, price_kop, max_sqlite_int):
    """Рассчитывает сумму строки с округлением half-up до копейки."""
    numerator = int(qty_milli) * int(price_kop)
    sign = -1 if numerator < 0 else 1
    amount = sign * ((abs(numerator) + 500) // 1000)
    if abs(amount) > int(max_sqlite_int):
        raise ValueError("Сумма строки превышает допустимый предел")
    return amount


def fmt_money(kop):
    """Форматирует целое число копеек в рубли."""
    value = int(kop)
    sign = "−" if value < 0 else ""
    rub, k = divmod(abs(value), 100)
    s = f"{rub:,}".replace(",", "\u00a0")
    return f"{sign}{s},{k:02d}\u00a0₽"


def fmt_signed_money(kop):
    """Форматирует отклонение цены со знаком, включая отрицательные копейки."""
    value = int(kop)
    return ("−" if value < 0 else "+") + fmt_money(abs(value))


def _plural(n, forms):
    n = abs(int(n)) % 100
    if 11 <= n <= 19:
        return forms[2]
    d = n % 10
    if d == 1:
        return forms[0]
    if 2 <= d <= 4:
        return forms[1]
    return forms[2]


_ONES_M = ["", "один", "два", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять"]
_ONES_F = ["", "одна", "две", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять"]
_TEENS = ["десять", "одиннадцать", "двенадцать", "тринадцать", "четырнадцать",
          "пятнадцать", "шестнадцать", "семнадцать", "восемнадцать", "девятнадцать"]
_TENS = ["", "", "двадцать", "тридцать", "сорок", "пятьдесят", "шестьдесят",
         "семьдесят", "восемьдесят", "девяносто"]
_HUNDREDS = ["", "сто", "двести", "триста", "четыреста", "пятьсот", "шестьсот",
             "семьсот", "восемьсот", "девятьсот"]


def _three_digits_words(n, feminine):
    parts = []
    h, rest = divmod(int(n), 100)
    if h:
        parts.append(_HUNDREDS[h])
    if 10 <= rest <= 19:
        parts.append(_TEENS[rest - 10])
    else:
        t, o = divmod(rest, 10)
        if t:
            parts.append(_TENS[t])
        if o:
            parts.append((_ONES_F if feminine else _ONES_M)[o])
    return parts


def amount_in_words(kop):
    """Сумма прописью по-русски для документов."""
    total_kop = int(kop)
    rub, k = divmod(abs(total_kop), 100)
    if rub == 0:
        rub_words = "ноль"
    else:
        parts = []
        scales = [(1_000_000_000, ("миллиард", "миллиарда", "миллиардов"), False),
                  (1_000_000, ("миллион", "миллиона", "миллионов"), False),
                  (1_000, ("тысяча", "тысячи", "тысяч"), True)]
        n = rub
        for value, forms, feminine in scales:
            chunk, n = divmod(n, value)
            if chunk:
                parts.extend(_three_digits_words(chunk, feminine))
                parts.append(_plural(chunk, forms))
        if n:
            parts.extend(_three_digits_words(n, False))
        rub_words = " ".join(parts)
    result = (f"{rub_words} {_plural(rub, ('рубль', 'рубля', 'рублей'))} "
              f"{k:02d} {_plural(k, ('копейка', 'копейки', 'копеек'))}")
    if total_kop < 0:
        result = "минус " + result
    return result[:1].upper() + result[1:]
