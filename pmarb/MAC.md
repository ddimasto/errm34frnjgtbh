# Запуск на macOS

Зависимостей нет — только стандартная библиотека Python 3. Никакого `pip install`.

## 1. Проверить python3
```bash
python3 --version
```
Если команда не найдена — поставить Command Line Tools (или `brew install python`):
```bash
xcode-select --install
```

## 2. Проверить геоблок (до всего остального)
```bash
curl -s https://polymarket.com/api/geoblock
```
Ожидаемый ответ: `{"blocked":false,"ip":"...","country":"..."}`.
Если `"blocked":true` — открывать позиции нельзя (RU и BY в списке close-only).

## 3. Распаковать
```bash
cd ~/Downloads
unzip pmarb.zip
```
Появится папка `pmarb/`.

**ВАЖНО:** команды запускаются из `~/Downloads`, то есть из папки, **содержащей** `pmarb/`,
а не изнутри неё. Модуль вызывается как `python3 -m pmarb.<имя>`.

## 4. Прогнать
```bash
cd ~/Downloads

python3 -m pmarb.selftest                          # доказать корректность математики комиссий
python3 -m pmarb.maker --budget 100 --max-days 2   # живой список рынков под $100
python3 -m pmarb.maker --all                       # все котable-рынки + сколько ловушек отсеяно
python3 -m pmarb.scan --pages 40                   # полный скан арбитража (~90 сек)
python3 -m pmarb.insights                          # экраны carry / spread / rewards
python3 -m pmarb.report                            # статический HTML-отчёт
python3 -m pmarb.serve                             # консоль с алертами -> http://localhost:8080
```

Результаты (`live.json`, `shortlist.json`, `polymarket_console.html`, `alerts.jsonl`,
`snapshot.json.gz`) пишутся в текущую папку.

## Примечания
- `--pages 40` = ~2000 событий, ~22 000 книг. Полный скан идёт ~90 секунд.
  Gamma отдаёт максимум 50 событий на страницу и ограничивает offset ~2500.
- Рынки короткие: список из `maker --budget` протухает за несколько часов. Обновляй перед каждой сессией.
- Сканер read-only: ключей не просит, ордеров не выставляет, кошелёк не трогает.
