# -*- coding: utf-8 -*-
"""
stop.py — отменяет текущий заказ Clore из .env и сообщает в Telegram.

В Clore.ai нет «остановки с сохранением диска», как у некоторых других площадок:
отмена заказа освобождает сервер и удаляет контейнер вместе со скачанными весами.
Следующий деплой качает модель заново.

  python stop.py                       # отменить заказ из .env (и все заказы прерванной гонки)
  python stop.py --order 12345         # отменить конкретный заказ
  python stop.py --issue "GPU падает"  # приложить жалобу на хост
"""
import argparse
import sys
import time

import history
from clore import CloreError, order_access
from deploy import (PROVIDERS, cancel_order_safe, cancel_pending, client, env_list, env_list_edit,
                    load_env, log, opencode_forget, order_provider, provider_key, provider_of,
                    save_env_keys, tg, wallet_balances)

# Отмену повторяем долго и настойчиво: неотменённый заказ тикает до конца срока
# аренды, а это у Clore до 48 часов.
ATTEMPTS = 6
RETRY_PAUSE = 20


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--order", type=int, help="id заказа Clore (по умолчанию из .env)")
    ap.add_argument("--issue", help="описание проблемы для Clore (необязательно)")
    args = ap.parse_args()

    env = load_env()
    # Заказ, названный номером, мог быть взят на другой подключённой площадке — это помнит
    # журнал аренд. Без этого он «не находился», хотя продолжал оплачиваться
    prov = provider_of(env)
    if args.order:
        known = (history.orders().get(str(args.order)) or {}).get("provider")
        prov = known if known in PROVIDERS else prov
    if not provider_key(env, prov):
        log(f"в .env нет {PROVIDERS[prov]['key']}")
        return 1
    # Идущие деплои держат номера своих заказов в RACE_ORDERS. Если программа упала посреди
    # гонки, их там может быть десяток, и все оплачиваются — отменяем каждый
    race = [int(x) for x in env_list(env, "RACE_ORDERS") if x.isdigit()]
    failed = False       # что-то отменить не удалось — но остальное всё равно отменяем
    if not args.order and (race or env.get("PENDING_SERVER")):
        left = []
        for r in race:
            # заказы разных деплоев бывают с разных площадок — каждую помнит журнал аренд
            cli = client(env, provider=order_provider(env, r))
            if cancel_order_safe(cli, r, None, attempts=ATTEMPTS, pause=RETRY_PAUSE) is None:
                log(f"заказ {r} отменён")
                env_list_edit("RACE_ORDERS", drop=[r])
            else:
                left.append(r)
                log(f"⛔ заказ {r} отменить не удалось — он оплачивается")
        # заказы, которые создавались в момент обрыва деплоя: номера нет, есть только сервер
        pending_ok = cancel_pending(env, attempts=ATTEMPTS, pause=RETRY_PAUSE)
        failed = bool(left) or not pending_ok
        if not env.get("ORDER"):
            return 1 if failed else 0

    oid = args.order or env.get("ORDER")
    if not oid:
        log("в .env нет ORDER и не передан --order")
        return 1
    # Ссылки в .env стираем, только если отменяем именно тот заказ, что там записан:
    # иначе «stop.py --order 555» стирал номер другого, работающего заказа
    blank = ({"ORDER": "", "SERVER": "", "API_URL": "", "SSH": ""}
             if str(oid) == str(env.get("ORDER") or "") else {})

    clore = client(env, provider=prov)
    # Отмена — денежный путь: если она не прошла, сервер тикает до конца срока аренды
    # (у Clore это до 48 часов). Разовый сбой сети не должен останавливать попытки.
    order, spend, last = None, None, None
    for attempt in range(ATTEMPTS):
        try:
            order = clore.order(oid)
            if not order:
                save_env_keys(blank)
                if str(oid) in history.orders():
                    history.record("end", order=oid, how="gone")   # стоимость больше не растёт
                    opencode_forget(oid)
                if last:
                    # ответ на отмену потерялся по дороге, но заказа больше нет — она прошла
                    log(f"заказ {oid} отменён")
                    return 1 if failed else 0
                log(f"заказ {oid} не найден среди активных (уже отменён?)")
                return 1
            spend = order.get("spend")
            clore.cancel_order(oid, args.issue)
            break
        except CloreError as e:
            last = e
            if attempt < ATTEMPTS - 1:
                log(f"отмена не прошла ({str(e)[:70]}) — повтор {attempt + 1}/{ATTEMPTS - 1} "
                    f"через {RETRY_PAUSE} с")
                time.sleep(RETRY_PAUSE)
    else:
        e = last
        log(f"⛔ {e}")
        # Clore сам гасит заказ, когда контейнер завершился: отменять уже нечего,
        # но ссылки на мёртвый сервер надо убрать, иначе UI продолжит их показывать
        if "not_active" in str(getattr(e, "detail", "") or "") or e.code == 4:
            log("заказ уже неактивен — чищу ссылки на него в .env")
            save_env_keys(blank)
        return 1

    host = order_access(order).get("host") or "?"
    log(f"заказ {oid} отменён (сервер {order.get('si')}, {host})")
    history.record("end", order=oid, how="stop")
    save_env_keys(blank)
    opencode_forget(oid)

    # Заказ уже отменён. Справка о балансе — необязательный шаг: разовый сбой сети на нём
    # не должен выглядеть как неудачная отмена, иначе пользователь полезет отменять снова.
    try:
        rates = clore.currency_rates()
        balances = wallet_balances(clore)
        bal_usd = sum(amount * rates.get(cur, 0) for cur, amount in balances.items())
        rate = rates.get(order.get("currency") or "")
        spent = ""
        if isinstance(spend, (int, float)):
            if rate:
                history.record("end", order=oid, how="stop", spend_usd=round(spend * rate, 4))
            spent = (f"\nПотрачено: ${spend * rate:.2f}" if rate
                     else f"\nПотрачено: {spend:.8f} {order.get('currency')}")
        tg(env, f"🗑 Clore: заказ {oid} отменён, сервер освобождён (веса удалены вместе "
                f"с контейнером).{spent}\nБаланс: ≈${bal_usd:.2f}")
    except CloreError as e:
        log(f"заказ отменён; баланс показать не удалось ({e})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
