#!/usr/bin/env python3
"""Автосборщик цен на ноутбуки в Польше.

Источники (открытые страницы, без обхода защит):
  * Skąpiec.pl — сравнение цен: x-kom, Media Expert, MediaMarkt, RTV Euro AGD, Morele, Avans, Empik и др.
  * Morele.net — прямая сверка цены и наличия.

Запуск: python tracker/scrape.py [--dry-run] [--save-pages DIR]
Обновляет data.json, пишет новые события в tracker/events.json (для уведомлений).
"""
import argparse, datetime as dt, html, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, 'data.json')
CONF = os.path.join(ROOT, 'tracker', 'config.json')
EVENTS = os.path.join(ROOT, 'tracker', 'events.json')
TZ = ZoneInfo('Europe/Warsaw')
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
DELAY = 1.5

log = lambda *a: print(*a, file=sys.stderr, flush=True)
_cache, _save_dir, _n = {}, None, [0]
_fail = {}  # хост -> последняя ошибка (для отчёта о блокировках)


def fetch(url):
    if url in _cache:
        return _cache[url]
    for attempt in range(3):
        try:
            time.sleep(DELAY)
            req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept-Language': 'pl-PL,pl;q=0.9',
                                                       'Accept': 'text/html,application/xhtml+xml'})
            with urllib.request.urlopen(req, timeout=40) as r:
                text = r.read().decode('utf-8', 'replace')
            _cache[url] = text
            if _save_dir:
                _n[0] += 1
                with open(os.path.join(_save_dir, f'{_n[0]:03d}.html'), 'w') as f:
                    f.write(f'<!-- {url} -->\n' + text)
            return text
        except Exception as e:  # noqa
            log(f'  ! {url} попытка {attempt + 1}: {e}')
            host = urllib.parse.urlparse(url).netloc
            _fail.setdefault(host, {})[str(e)[:40]] = _fail.get(host, {}).get(str(e)[:40], 0) + 1
            time.sleep(5 * (attempt + 1))
    _cache[url] = None
    return None


# ---------- Skąpiec ----------

def skapiec_app(text):
    if not text:
        return None
    s = text.find('window.__APP__ = (')
    if s < 0:
        return None
    s += len('window.__APP__ = (')
    e = text.find('</script>', s)
    try:
        return json.loads(text[s:e].rstrip().rstrip(';').rstrip(')'))
    except Exception:
        return None


def skapiec_search(query, pages=1):
    out = []
    for page in range(1, pages + 1):
        url = 'https://www.skapiec.pl/szukaj?query=' + urllib.parse.quote(query) + (f'&page={page}' if page > 1 else '')
        d = skapiec_app(fetch(url))
        items = (((d or {}).get('init') or {}).get('products') or {}).get('items') or []
        for it in items:
            attrs = {a.get('label'): a.get('value') for a in it.get('attributes') or []}
            out.append({'id': it['id'], 'name': html.unescape(it.get('name', '')), 'min': it.get('minPrice'),
                        'screen': attrs.get('Ekran') or '', 'gpu': attrs.get('Karta graficzna') or '',
                        'url': 'https://www.skapiec.pl' + it.get('url', f"/site/cat/17/comp/{it['id']}")})
        total = (((d or {}).get('init') or {}).get('products') or {}).get('count') or 0
        if page * 20 >= total or not items:
            break
    return out


def skapiec_offers(comp_url):
    d = skapiec_app(fetch(comp_url))
    prod = ((d or {}).get('init') or {}).get('product') or {}
    res = []
    for o in (prod.get('offers') or {}).get('items') or []:
        if o.get('price'):
            res.append({'dealer': (o.get('dealer') or {}).get('name') or '?', 'price': float(o['price']),
                        'url': o.get('url') or comp_url, 'src': 'Skąpiec', 'desc': html.unescape(o.get('description') or '')})
    return res


# ---------- Morele ----------

def morele_search(query):
    url = 'https://www.morele.net/wyszukiwarka/?q=' + urllib.parse.quote_plus(query)
    text = fetch(url)
    if not text:
        return []
    m = re.search(r'<script type="application/json" data-serialize-id="search">(.*?)</script>', text, re.S)
    if not m:
        return []
    try:
        items = json.loads(m.group(1)).get('items') or []
    except Exception:
        return []
    res = []
    for it in items:
        if it.get('marketplace') or not it.get('available') or not it.get('price'):
            continue
        link = re.search(r'href="(https://www\.morele\.net/[^"]*-%s/)"' % it['id'], text)
        res.append({'name': html.unescape(it.get('name', '')), 'dealer': 'Morele', 'price': float(it['price']),
                    'url': link.group(1) if link else url, 'src': 'Morele'})
    return res


# ---------- прямые карточки товара (мета-теги product:price) ----------

def direct_page(url, shop):
    text = fetch(url)
    if not text:
        return []
    def meta(prop):
        m = re.search(r'<meta[^>]+property="%s"[^>]+content="([^"]*)"' % re.escape(prop), text) or \
            re.search(r'<meta[^>]+content="([^"]*)"[^>]+property="%s"' % re.escape(prop), text)
        return m.group(1) if m else None
    price = meta('product:sale_price:amount') or meta('product:price:amount')
    if not price:
        return []
    avail = (meta('product:availability') or '') + ' ' + ' '.join(re.findall(r'"availability"\s*:\s*"([^"]+)"', text)[:1])
    if re.search(r'(?i)outofstock|out of stock|discontinued|soldout', avail):
        return []
    cond = meta('product:condition') or 'new'
    title = (re.search(r'<title[^>]*>([^<]*)', text) or [None, ''])[1]
    return [{'name': html.unescape(title), 'dealer': shop, 'price': float(price), 'url': url, 'src': shop,
             'desc': '' if cond == 'new' else 'stan: ' + cond}]


# ---------- Allegro (официальный REST API, нужен ключ приложения) ----------

_allegro_token = [None]


def allegro_token():
    if _allegro_token[0] is None:
        cid, sec = os.environ.get('ALLEGRO_CLIENT_ID'), os.environ.get('ALLEGRO_CLIENT_SECRET')
        _allegro_token[0] = ''
        if cid and sec:
            import base64
            req = urllib.request.Request('https://allegro.pl/auth/oauth/token?grant_type=client_credentials', method='POST',
                                         headers={'Authorization': 'Basic ' + base64.b64encode(f'{cid}:{sec}'.encode()).decode()})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    _allegro_token[0] = json.load(r).get('access_token', '')
            except Exception as e:  # noqa
                log(f'  ! Allegro: не удалось получить токен: {e}')
    return _allegro_token[0]


ALLEGRO_STATUS = {'enabled': False, 'error': None}


def allegro_search(query, conf):
    tok = allegro_token()
    if not tok:
        return []
    ALLEGRO_STATUS['enabled'] = True
    url = ('https://api.allegro.pl/offers/listing?' +
           urllib.parse.urlencode({'phrase': query, 'sort': '+price', 'limit': 40, 'parameter.11323': '11323_1'}))
    try:
        time.sleep(DELAY)
        req = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + tok,
                                                   'Accept': 'application/vnd.allegro.public.v1+json'})
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.load(r)
    except urllib.error.HTTPError as e:
        ALLEGRO_STATUS['error'] = f'HTTP {e.code}: {e.read()[:200].decode("utf-8", "replace")}'
        return []
    except Exception as e:  # noqa
        ALLEGRO_STATUS['error'] = str(e)
        return []
    res = []
    only_co = conf.get('allegro', {}).get('only_company_sellers', True)
    for it in (d.get('items') or {}).get('promoted', []) + (d.get('items') or {}).get('regular', []):
        seller = it.get('seller') or {}
        if only_co and not seller.get('company'):
            continue
        try:
            price = float(it['sellingMode']['price']['amount'])
        except Exception:
            continue
        label = 'Allegro' + (' (Super Sprzedawca)' if seller.get('superSeller') else '')
        res.append({'name': it.get('name', ''), 'dealer': label, 'price': price,
                    'url': f"https://allegro.pl/oferta/{it.get('id')}", 'src': 'Allegro', 'desc': ''})
    return res


# ---------- логика ----------

def norm(s):
    return re.sub(r'\s+', ' ', s or '').strip()


def matches(name, spec):
    return all(re.search(p, name, re.I) for p in spec.get('match', [])) and \
        not any(re.search(p, name, re.I) for p in spec.get('exclude', []))


def trusted(dealer, conf):
    d = dealer.lower()
    return any(t in d for t in conf['trusted_dealers'])


def shop_name(dealer):
    d = dealer.lower()
    for key, nice in [('x-kom', 'x-kom'), ('mediaexpert', 'Media Expert'), ('media expert', 'Media Expert'),
                      ('mediamarkt', 'MediaMarkt'), ('euro', 'RTV Euro AGD'), ('morele', 'Morele'),
                      ('komputronik', 'Komputronik'), ('neonet', 'Neonet'), ('avans', 'Avans'), ('sferis', 'Sferis'),
                      ('empik', 'Empik'), ('electro', 'Electro'), ('techlord', 'Techlord'), ('oleole', 'OleOle')]:
        if key in d:
            return nice
    return dealer


def screen_inches(item):
    for s in (item.get('screen', ''), item.get('name', '')):
        m = re.search(r'(1[3-9])(?:[.,](\d))?\s*(?:"|”|″|cali|inch)', s)
        if m:
            return float(m.group(1) + '.' + (m.group(2) or '0'))
    return None


GPU_RE = re.compile(r'RTX\s?50(60|70|80|90)(\s?Ti)?', re.I)


def gpu_of(item):
    m = GPU_RE.search(item.get('gpu', '') + ' ' + item.get('name', ''))
    return ('RTX 50' + m.group(1) + (' Ti' if m.group(2) else '')) if m else None


def price_offer(oid, spec, conf):
    """Все найденные цены надёжных магазинов для предложения."""
    found = []
    seen_comp = set()
    for q in spec.get('skapiec', []):
        for it in skapiec_search(q, pages=2):
            if it['id'] in seen_comp or not matches(it['name'], spec):
                continue
            seen_comp.add(it['id'])
            for o in skapiec_offers(it['url']):
                o['name'] = it['name']
                found.append(o)
    if spec.get('morele'):
        for o in morele_search(spec['morele']):
            if matches(o['name'], spec):
                found.append(o)
    for d in spec.get('direct', []):
        found.extend(direct_page(d['url'], d['shop']))  # точная карточка товара — без фильтра по названию
    if spec.get('allegro'):
        for o in allegro_search(spec['allegro'], conf):
            if matches(o['name'], spec):
                found.append(o)
    bad = re.compile(conf['bad_condition'])
    ok = []
    for o in found:
        # Allegro через Skąpiec: продавец неизвестен — учитываем отдельно, без сигнала «брать»
        o['mp'] = o['src'] != 'Allegro' and 'allegro' in o['dealer'].lower()
        if not (trusted(o['dealer'], conf) or o['src'] == 'Allegro' or o['mp']):
            continue
        # распродано в магазине, но сравнение цен ещё показывает старую цену (список ведёт Claude вручную)
        if any(ig['dealer'] in o['dealer'].lower() and round(o['price']) == ig['price']
               and dt.datetime.now(TZ).date().isoformat() <= ig['until'] for ig in spec.get('ignore', [])):
            log(f"  - {oid}: пропускаю {o['dealer']} {o['price']} — отмечено как распродано")
            continue
        o['bad'] = bool(bad.search(o.get('desc', '') + ' ' + o.get('name', '')))
        ok.append(o)
    return ok


def discover(conf, tracked_names):
    disc = conf['discovery']
    seen, res = set(), []
    for q in disc['queries']:
        for it in skapiec_search(q, pages=2):
            if it['id'] in seen:
                continue
            seen.add(it['id'])
            name = norm(it['name'])
            if any(re.search(p, name, re.I) for p in disc['exclude']):
                continue
            if any(not sp.get('manual') and sp.get('match') and matches(name, sp) for sp in conf['offers'].values()):
                continue  # это уже отслеживаемое предложение
            fam = next((f for f in disc['families'] if re.search(f['match'], name, re.I)), None)
            if not fam:
                continue
            inch, gpu = screen_inches(it), gpu_of(it)
            if not gpu or gpu == 'RTX 5060' or (inch is not None and inch < 16):
                continue  # RTX 5060 — только как исключение, его оценивает Claude вручную
            if not it.get('min') or it['min'] > disc['max_price']:
                continue
            bad = re.compile(conf['bad_condition'])
            offers = [o for o in skapiec_offers(it['url']) if trusted(o['dealer'], conf)]
            if not offers:
                continue
            best = min(offers, key=lambda o: o['price'])
            res.append({'condition': 'витрина/аутлет' if bad.search(best.get('desc', '')) else 'новый','family': fam['name'], 'confirmed': fam['confirmed'], 'name': name[:140], 'gpu': gpu,
                        'screen_in': inch, 'price_pln': round(best['price']), 'shop': shop_name(best['dealer']),
                        'url': it['url']})
    res.sort(key=lambda r: r['price_pln'])
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--save-pages')
    ap.add_argument('--no-discovery', action='store_true')
    args = ap.parse_args()
    global _save_dir
    if args.save_pages:
        _save_dir = args.save_pages
        os.makedirs(_save_dir, exist_ok=True)

    conf = json.load(open(CONF))
    data = json.load(open(DATA))
    now = dt.datetime.now(TZ)
    today = now.date().isoformat()
    budget, alert = data['budget_pln'], data['alert_pln']
    events, report = [], {'checked_at': now.isoformat(timespec='minutes'), 'offers': {}, 'errors': []}
    state = data.setdefault('bot', {})
    alerted = state.setdefault('alerted', {})

    def add_alert(level, text, key, price):
        prev = alerted.get(key)
        if prev is not None and price >= prev * 0.98:
            return  # уже сообщали о такой (или лучшей) цене
        alerted[key] = price
        data['alerts'].append({'date': today, 'level': level, 'text': text})
        events.append({'level': level, 'text': text})

    ok_sources = 0
    for o in data['offers']:
        spec = conf['offers'].get(o['id'])
        if not spec or spec.get('manual'):
            report['offers'][o['id']] = 'ручная проверка'
            continue
        try:
            found = price_offer(o['id'], spec, conf)
        except Exception as e:  # noqa
            report['errors'].append(f"{o['id']}: {e}")
            continue
        if not found:
            report['offers'][o['id']] = 'не найдено'
            o['auto_status'] = 'не найдено автоматически (Skąpiec/Morele) — проверить в x-kom/Ceneo'
            continue
        ok_sources += 1
        o.pop('auto_status', None)
        mp = [x for x in found if x['mp'] and not x['bad']]
        found = [x for x in found if not x['mp']]
        good = [x for x in found if not x['bad']]
        bad = [x for x in found if x['bad']]
        old = o.get('price_pln')
        if mp:
            m = min(mp, key=lambda x: x['price'])
            mprice = round(m['price'])
            ref = min([x['price'] for x in good] + [old or 10 ** 9])
            if mprice < ref * 0.97:
                o['allegro_note'] = f"На Allegro от {mprice} zł (продавец не проверен): {m['url']}"
                add_alert('info', f"{o['model']}: на Allegro от {mprice} zł — проверить продавца и комплектацию.",
                          f"mp:{o['id']}", mprice)
            else:
                o.pop('allegro_note', None)
        else:
            o.pop('allegro_note', None)
        if bad and (not good or min(bad, key=lambda x: x['price'])['price'] < min(good, key=lambda x: x['price'])['price']):
            b = min(bad, key=lambda x: x['price'])
            o['auto_note'] = f"Есть дешевле, но с витрины/аутлет: {round(b['price'])} zł в {shop_name(b['dealer'])}"
        else:
            o.pop('auto_note', None)
        if not good:
            report['offers'][o['id']] = 'только витрина/аутлет'
            continue
        best = min(good, key=lambda x: (x['price'], x['src'] == 'Allegro', x['src'] == 'Skąpiec'))
        price = round(best['price'])
        # Цена выросла, а магазин прежней цены нам не виден (например x-kom вне Skąpiec)? Не верим росту.
        old_shops = [p.strip().lower() for p in re.split(r'[/,(]', o.get('shop', '')) if p.strip()]
        seen_shops = {shop_name(x['dealer']).lower() for x in good}
        if old and price > old and not any(any(sh.startswith(s2[:5]) for s2 in seen_shops) for sh in old_shops):
            report['offers'][o['id']] = f"дешевле {old} zł не найдено ({price} zł), прежний магазин не виден — цену не меняю"
            o['auto_status'] = f"прежняя цена не подтверждена автоматически; у других магазинов от {price} zł"
            continue
        same = sorted({shop_name(x["dealer"]) for x in good if round(x['price']) == price})
        shop = ' / '.join(same[:3])
        report['offers'][o['id']] = f"{price} zł ({shop}); было {old}"
        name = f"{o['model']} ({o['config'].split(' · ')[1]}/{o['config'].split(' · ')[2]})" if o['config'].count(' · ') >= 2 else o['model']

        # цена заметно выросла — разрешаем снова сообщить о будущем снижении
        if alerted.get(f"drop:{o['id']}") and price > alerted[f"drop:{o['id']}"] * 1.03:
            alerted[f"drop:{o['id']}"] = price
            alerted.pop(f"deal:{o['id']}", None)
        # подозрительно резкое падение — сообщаем как info, без «брать»
        suspicious = old and price < old * 0.6
        if old and price <= old * 0.95 and not suspicious:
            add_alert('drop', f"{name}: {old} → {price} zł в {shop} (−{round((old - price) / old * 100)}%).",
                      f"drop:{o['id']}", price)
        if suspicious:
            add_alert('info', f"{name}: цена {price} zł в {shop} — подозрительно низкая, проверить вручную.",
                      f"sus:{o['id']}", price)
        tier_ok = bool(re.search(r'RTX ?50(70|80|90)', o.get('gpu', ''))) or bool(o.get('gpu_exception'))
        good_gpu = tier_ok and o.get('tgp_confirmed') and (o.get('tgp_w') or 0) >= 100
        if not suspicious and tier_ok and ((o['status'] == 'top' and price <= alert) or (good_gpu and price <= budget)):
            add_alert('deal', f"{name} — {price} zł в {shop}. " +
                      ('Ниже цели 6500 zł — можно брать.' if price <= alert else 'В бюджете.'),
                      f"deal:{o['id']}", price)

        o['price_pln'] = price
        o['shop'] = shop
        o['url'] = best['url']
        if price < o.get('lowest_seen_pln', 10 ** 9):
            o['lowest_seen_pln'], o['lowest_seen_date'] = price, today
        # история: одна запись на предложение в день (последняя цена дня)
        h = next((x for x in data['history'] if x['date'] == today and x['id'] == o['id']), None)
        src = f"Автопроверка: {shop}"
        if h:
            h['price_pln'], h['source'] = price, src
        else:
            data['history'].append({'date': today, 'id': o['id'], 'price_pln': price, 'source': src})

    # поиск акций на подходящие модели, которых нет в списке
    market = []
    if not args.no_discovery:
        try:
            market = discover(conf, [o['model'] for o in data['offers']])
        except Exception as e:  # noqa
            report['errors'].append(f'discovery: {e}')
        for m in market:
            if m['price_pln'] <= budget:
                lvl = 'deal' if m['confirmed'] and m['condition'] == 'новый' else 'info'
                tail = '' if m['confirmed'] else ' Серия ещё не проверена по TGP/слотам.'
                if m['condition'] != 'новый':
                    tail += ' Это товар с витрины/аутлет — проверить состояние.'
                add_alert(lvl, f"{m['family']} ({m['gpu']}) — {m['price_pln']} zł в {m['shop']}: {m['name'][:90]}.{tail}",
                          f"mkt:{m['name'][:60]}", m['price_pln'])
        data['market'] = {'checked_at': report['checked_at'], 'items': market[:25]}

    data['alerts'] = data['alerts'][-60:]
    report['market'] = len(market)

    # итог
    tops = sorted([o for o in data['offers'] if o['status'] == 'top'], key=lambda o: o['price_pln'])
    if tops and ok_sources:
        b = tops[0]
        gap = b['price_pln'] - alert
        cfg = ' · '.join(b['config'].split(' · ')[1:3])
        verdict = ('ниже цели — можно брать!' if gap <= 0 else f'до цели {alert} zł не хватает {gap} zł.')
        budget_ok = sorted([o for o in data['offers'] if o['price_pln'] <= budget and o.get('tgp_confirmed')
                            and (re.search(r'RTX ?50(70|80|90)', o.get('gpu', '')) or o.get('gpu_exception'))
                            and (o.get('tgp_w') or 0) >= 100 and not o.get('auto_status')
                            and not re.search(r'(?i)outlet|аутлет', o['model'] + ' ' + o.get('shop', ''))],
                           key=lambda o: o['price_pln'])
        extra = ''
        if budget_ok:
            c = budget_ok[0]
            extra = f" В бюджете: {c['model']} ({c['gpu']}) за {c['price_pln']} zł в {c['shop']}."
        cheaper = [m for m in market if m['confirmed'] and m['condition'] == 'новый' and m['price_pln'] <= budget
                   and not any(m['price_pln'] == o['price_pln'] for o in data['offers'])]
        if cheaper:
            c = cheaper[0]
            extra += f" Новая находка в бюджете: {c['family']} ({c['gpu']}) за {c['price_pln']} zł в {c['shop']}."
        data['summary'] = (f"Автопроверка {now:%d.%m %H:%M}: лучшая цена фаворита — {b['model']} ({cfg}) "
                           f"{b['price_pln']} zł в {b['shop']}, {verdict}{extra}")
    for host, errs in _fail.items():
        report['errors'].append(f"{host}: " + ', '.join(f'{k} ×{v}' for k, v in errs.items()))
    state['source_errors'] = report['errors'][:10]
    state['last_run'] = report['checked_at']
    state['last_ok_sources'] = ok_sources
    if ok_sources:
        data['updated_at'] = report['checked_at']

    print(json.dumps(report, ensure_ascii=False, indent=1))
    if ok_sources == 0:
        log('!!! ни один источник не дал цен — data.json не меняю')
        json.dump({'failed': True, 'events': [], 'report': report}, open(EVENTS, 'w'), ensure_ascii=False, indent=1)
        sys.exit(2)
    json.dump({'failed': False, 'events': events, 'report': report}, open(EVENTS, 'w'), ensure_ascii=False, indent=1)
    if not args.dry_run:
        with open(DATA, 'w') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write('\n')


if __name__ == '__main__':
    main()
