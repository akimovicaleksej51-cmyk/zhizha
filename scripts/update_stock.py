#!/usr/bin/env python3
"""
Регулярное (каждый час) обновление остатков и ассортимента сайта по каталогу vapeopt.site.

Что делает:
  1. Скачивает каталог vapeopt.site (магазин на Tilda) через его API.
  2. Для каждой позиции сайта находит её товар на vapeopt.site по scripts/source_map.json
     и обновляет остатки по каждому вкусу/цвету/сопротивлению.
     - новый вкус у источника — добавляется;
     - вкус пропал у источника — ставится 0 («Нет в наличии»);
     - позиции с сайта никогда не удаляются, цены существующих позиций не меняются.
  3. Товары, которые появились на vapeopt.site в наличии и которых нет на сайте,
     добавляются с наценкой по правилам ниже и пометкой «новинка».
  Товары, которые не нужны на сайте, хранятся в source_map.json с ключом «_skip|…» —
  они не обновляются и не добавляются заново.
  4. Пишет отчёт (report.md); если есть новинки — new_items.md для уведомления.

Запуск: python3 scripts/update_stock.py [--dry-run] [--source p1.json p2.json ...]
Только стандартная библиотека Python 3.
"""
import argparse, html, json, math, os, re, sys, time, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX = os.path.join(ROOT, 'index.html')
MAP_FILE = os.path.join(ROOT, 'scripts', 'source_map.json')

SITE_URL = 'https://vapeopt.site/'
STOREPART, RECID = '236985262941', '1662458671'   # запасные значения, если не удастся прочитать со страницы
API_HOSTS = ['store.tildaapi.biz', 'store.tildaapi.com', 'store.tildacdn.biz', 'store.tildacdn.com']

# Разделы vapeopt.site -> разделы сайта
PARTS = {801664141901: 'liquids', 149802866451: 'disposables', 653253460351: 'parts',
         302464414891: 'pods', 777842614722: 'pouches'}

MIN_SOURCE_PRODUCTS = 300      # если каталог пришёл подозрительно маленьким — ничего не трогаем
MAX_MISSING_SHARE = 0.15       # если не нашлось больше 15% позиций сайта — ничего не трогаем


# ---------- цены для новых товаров ----------
def round_to(x, step):
    return math.floor(x / step + 0.5) * step

def new_price(cat, p):
    """Наценка как в прошлых обновлениях (цена источника p -> цена сайта)."""
    if cat == 'liquids':
        return p + 4
    if cat == 'disposables':
        return max(round_to(p * 1.55, 5), p + 7)
    if cat == 'pods':
        return round_to(p * 1.2, 5)
    if cat == 'parts':
        return p + max(1.5, round_to(p * 0.15, 1))
    if cat == 'pouches':
        return 13
    return p

def fmt_price(x):
    x = round(x, 2)
    s = str(int(x)) if x == int(x) else ('%g' % x).replace('.', ',')
    return s + ' Br'


# ---------- загрузка источника ----------
def http_get(url, timeout=60):
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (stock-sync)'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode('utf-8', 'replace')

def store_ids():
    try:
        page = http_get(SITE_URL)
        sp = re.search(r"storepart\s*:\s*'?(\d{8,})", page)
        rid = re.search(r"t_store_init\('(\d+)'", page)
        if sp and rid:
            return sp.group(1), rid.group(1)
    except Exception as e:
        print('Не удалось прочитать страницу vapeopt.site, беру сохранённые идентификаторы:', e)
    return STOREPART, RECID

def fetch_source():
    sp, rid = store_ids()
    last_err = None
    for host in API_HOSTS:
        try:
            products, slice_n = [], 1
            while slice_n:
                url = ('https://%s/api/getproductslist/?storepartuid=%s&recid=%s&c=%d'
                       '&getparts=true&getoptions=true&slice=%d&size=500') % (host, sp, rid, int(time.time()), slice_n)
                data = json.loads(http_get(url))
                products += data.get('products') or []
                slice_n = data.get('nextslice') or None
                if slice_n and int(slice_n) > 20:
                    break
            if products:
                return products
        except Exception as e:
            last_err = e
            print('API %s недоступен: %s' % (host, e))
    raise SystemExit('Не удалось загрузить каталог vapeopt.site: %s' % last_err)

def as_list(x):
    if isinstance(x, (list, dict)):
        return x
    if not x:
        return []
    try:
        return json.loads(x)
    except Exception:
        import ast
        return ast.literal_eval(x)

def normalize_source(raw):
    out = {}
    for p in raw:
        opts = as_list(p.get('json_options'))
        key = opts[0]['title'] if opts else None
        variants = []
        for e in as_list(p.get('editions')):
            name = html.unescape(e.get(key, '')) if key else None
            try:
                q = int(float(e.get('quantity') or 0))
            except ValueError:
                q = 0
            variants.append((name, max(q, 0)))
        cats = [PARTS.get(int(x)) for x in as_list(p.get('partuids'))]
        out[int(p['uid'])] = {
            'uid': int(p['uid']),
            'title': html.unescape(p.get('title') or '').strip(),
            'price': float(p.get('price') or 0),
            'cats': [c for c in cats if c],
            'label': key,
            'n_opts': len(opts),
            'variants': variants,
        }
    return out


# ---------- сайт ----------
def load_site():
    s = open(INDEX, encoding='utf-8').read()
    i = s.index('var PRODUCTS = ') + len('var PRODUCTS = ')
    products, end = json.JSONDecoder().raw_decode(s, i)
    return s, i, end, products

def save_site(s, i, end, products):
    new = s[:i] + json.dumps(products, ensure_ascii=False, separators=(',', ':')) + s[end:]
    with open(INDEX, 'w', encoding='utf-8') as f:
        f.write(new)

def item_key(cat, it):
    return '%s|%s|%s' % (cat, it['name'], it.get('meta', ''))

def norm_title(t):
    t = html.unescape(t).lower().replace('ё', 'е')
    t = re.sub(r'(\d)\s+(mg|мг|%)', r'\1\2', t)
    return re.sub(r'[\s.,!\-()/\\&]+', ' ', t).strip()

def flavor_key(f):
    f = re.sub(r'[\s.,]+', ' ', (f or '').lower()).strip()
    return re.sub(r'\s+\d+%$', '', f)          # «FRESH LEMONADE 2%» == «FRESH LEMONADE»


# ---------- обновление одной позиции ----------
def update_item(cat, it, src, log):
    total_src = sum(q for _, q in src['variants'])
    if not it.get('flavors'):
        if 'qty' in it or not src['variants'] or src['variants'][0][0] is None:
            if it.get('qty') != total_src:
                log.append('%s: %s → %s' % (it['name'], it.get('qty'), total_src))
            changed = it.get('qty') != total_src
            it['qty'] = total_src
            return changed
        return False

    mine, old = it['flavors'], dict(it.get('stock') or {})
    names = [n for n, _ in src['variants']]
    new = {}
    if cat == 'parts' and len(names) == len(mine) and [flavor_key(n) for n in names] != [flavor_key(m) for m in mine]:
        # у расходников названия вариантов у нас переписаны вручную — сопоставляем по порядку
        for m, (_, q) in zip(mine, src['variants']):
            new[m] = q
    else:
        km = {flavor_key(m): m for m in mine}
        new = {m: 0 for m in mine}
        for n, q in src['variants']:
            if n is None:
                continue
            m = km.get(flavor_key(n))
            if m is None:
                mine.append(n)
                km[flavor_key(n)] = n
                new[n] = q
                log.append('%s %s: новый вариант «%s» (%d шт.)' % (it['name'], it.get('meta', ''), n, q))
            else:
                new[m] = q
    it['stock'] = {m: new.get(m, 0) for m in mine}
    return sum(1 for m in mine if old.get(m) != it['stock'][m])


# ---------- новые товары ----------
STRENGTH = re.compile(r'\s(\d+(?:[.,]\d+)?\s?(?:mg|мг|%))', re.I)

def split_title(title, cat):
    if cat in ('pods', 'parts'):
        m = re.match(r'(.*?)\s*\(([^()]*)\)\s*$', title)
        return (m.group(1), m.group(2)) if m else (title, '')
    m = STRENGTH.search(' ' + title)
    if m:
        start = m.start(1) - 1
        return title[:start].strip(), title[start:].strip()
    return title, ''

def build_new_item(cat, src):
    name, meta = split_title(src['title'], cat)
    price = new_price(cat, src['price'])
    it = {'name': name, 'meta': meta, 'price': fmt_price(price), 'isNew': True}
    if src['variants'] and src['variants'][0][0] is not None:
        it['flavors'] = [n for n, _ in src['variants']]
        it['stock'] = {n: q for n, q in src['variants']}
        label = src['label'] or ''
        if label and label.lower() != 'вкус':
            it['label'] = label
    else:
        q = sum(x for _, x in src['variants'])
        it['flavors'] = ['1 шт.']
        it['stock'] = {'1 шт.': q}
        it['label'] = 'Вариант'
    if cat == 'parts':
        it['showQty'] = True
    return it, price


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--source', nargs='*', help='готовые ответы API вместо загрузки (для проверки)')
    ap.add_argument('--no-new', action='store_true', help='не добавлять новые товары')
    args = ap.parse_args()

    if args.source:
        raw = [p for f in args.source for p in json.load(open(f))['products']]
    else:
        raw = fetch_source()
    src = normalize_source(raw)
    if len(src) < MIN_SOURCE_PRODUCTS:
        raise SystemExit('Каталог vapeopt.site пришёл неполным (%d товаров) — ничего не меняю.' % len(src))

    smap = json.load(open(MAP_FILE, encoding='utf-8'))
    s, i, end, products = load_site()

    by_title = {}
    for o in src.values():
        by_title.setdefault(norm_title(o['title']), []).append(o)

    changes, missing, details, new_items, total_items = 0, [], [], [], 0
    sold_before, sold_after = [], []
    for cat, items in products.items():
        for it in items:
            total_items += 1
            k = item_key(cat, it)
            uid = smap.get(k)
            o = src.get(int(uid)) if uid else None
            if o is None and not uid:
                cands = by_title.get(norm_title(it['name'] + ' ' + it.get('meta', ''))) or []
                if len(cands) == 1:
                    o = cands[0]
                    smap[k] = o['uid']
                    details.append('Сопоставлено по названию: %s → %s' % (k, o['title']))
            if o is None:
                missing.append(k)
                continue
            was = is_sold_out(it)
            changes += update_item(cat, it, o, details)
            now = is_sold_out(it)
            if was != now:
                (sold_after if now else sold_before).append('%s %s' % (it['name'], it.get('meta', '')))

    if total_items and len(missing) / total_items > MAX_MISSING_SHARE:
        raise SystemExit('Не нашлось %d из %d позиций на vapeopt.site — похоже на сбой источника, ничего не меняю.'
                         % (len(missing), total_items))

    if not args.no_new:
        used = {int(u) for u in smap.values() if u}
        for o in sorted(src.values(), key=lambda x: x['uid']):
            if o['uid'] in used or len(o['cats']) != 1 or o['n_opts'] > 1:
                continue
            if sum(q for _, q in o['variants']) <= 0:
                continue
            cat = o['cats'][0]
            it, price = build_new_item(cat, o)
            products[cat].append(it)
            smap[item_key(cat, it)] = o['uid']
            new_items.append((cat, it, o, price))

    # ---------- отчёт ----------
    CAT = {'liquids': 'Жидкости', 'disposables': 'Одноразки', 'pods': 'POD-системы', 'parts': 'Расходники', 'pouches': 'Паучи'}
    rep = ['## Обновление остатков с vapeopt.site — %s' % time.strftime('%d.%m.%Y %H:%M'), '',
           '- Изменено значений остатков: **%d**' % changes]
    if sold_after:
        rep.append('- Закончились (%d): %s' % (len(sold_after), '; '.join(sold_after)))
    if sold_before:
        rep.append('- Снова в наличии (%d): %s' % (len(sold_before), '; '.join(sold_before)))
    if missing:
        rep.append('- Не найдены на vapeopt.site (остатки не менялись): %s' % '; '.join(missing))
    if new_items:
        rep += ['', '### Новые товары (добавлены с автоматической ценой)', '',
                '| Раздел | Позиция | Цена vapeopt | Цена на сайте |', '|---|---|---|---|']
        for cat, it, o, price in new_items:
            rep.append('| %s | %s %s | %s | %s |' % (CAT[cat], it['name'], it['meta'], fmt_price(o['price']), it['price']))
    if details:
        rep += ['', '<details><summary>Подробности</summary>', ''] + ['- ' + d for d in details] + ['', '</details>']
    report = '\n'.join(rep) + '\n'
    print(report)
    open(os.path.join(ROOT, 'report.md'), 'w', encoding='utf-8').write(report)
    if new_items:   # уведомление только о новинках, чтобы не было писем каждый час
        open(os.path.join(ROOT, 'new_items.md'), 'w', encoding='utf-8').write(report)

    if args.dry_run:
        print('(проверка: файлы сайта не изменены)')
        return
    save_site(s, i, end, products)
    with open(MAP_FILE, 'w', encoding='utf-8') as f:
        json.dump(smap, f, ensure_ascii=False, indent=1)
        f.write('\n')


def is_sold_out(it):
    if not it.get('flavors'):
        return it.get('qty', 1) <= 0
    st = it.get('stock') or {}
    return bool(st) and all(v <= 0 for v in st.values())


if __name__ == '__main__':
    main()
