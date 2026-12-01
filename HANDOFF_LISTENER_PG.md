# Handoff: Lead Hunter listeners → Postgres + метрики лидов

Дата: 1 декабря 2026 (время ниже — UTC+8, Asia/Makassar).
Ветка с кодом: `cursor/listener-pg-sync-b59d` (репозиторий `tovgrishkoff/hunt`).

## Коротко

1. Состояние слушателей монитора (`bali-user-monitor`) теперь хранится в Postgres
   (`bali_bot`, схема `monitoring`). JSON-файлы монитор продолжает писать параллельно —
   это запасной путь для отката.
2. Каждый найденный лид пишется в `monitoring.lead_events`: чат, слушатель, ниши,
   страна, сколько подписчиков подошло и сколько получили, итог, задержка
   от сообщения в Telegram до обработки.
3. При старте монитора в `monitoring.listener_memberships` пишется полная карта
   «какой аккаунт в каких чатах состоит» (включая замьюченные).
4. Ops Admin: карточка «LH chats listened» на главной, разделы **Listeners** и
   **Lead metrics** на `/leadhunter`.

Скорость поиска лидов от переезда в базу не изменилась (горячий путь работает
из памяти). Цель — видеть распределение ресурсов и качество лидов, чтобы потом
перераспределять аккаунты и чаты на основе данных.

## Цифры на момент передачи

| Показатель | Значение |
|---|---|
| Слушается чатов (уникальных, без mute) | 3243 |
| В mute | 131 |
| В `known_chats.json` | ~1983 (130 из них не назначены слушателю) |
| Слушателей живых / в файле | 18 / 21 (20 в `listener_accounts.json` + primary) |
| Чатов только у 1 слушателя (без страховки) | 2241 |
| Чатов у 2 / у 3+ слушателей | 554 / 448 |
| Мест, занятых дублями | 2033 |
| Аккаунты у лимита 500 групп/каналов | primary 521, artur_biggest 500, lev_moiseev 499, rod_shaihutdinov 499 |
| Почти пустые аккаунты | deborah_clark, Nicegram, amy_acosta, anna_wiggins, jessica_oconnor, james_benjamin (4–14 чатов) |
| Не слушают (`AuthKeyDuplicated 2026-11-23`, нужна переавторизация) | igor_veru, olesya_slobogenko, valeri_samb |
| Разосланных лидов | ~4/час (92 за сутки по `lead_payloads.json`) |

## Что где лежит

### Монитор (`mvp2105`, живая директория на ветке другого агента)

| Файл | Что изменено |
|---|---|
| `backup_working_version/listener_state_pg.py` | Новый модуль: asyncpg-пул, чтение/запись `monitoring.*`. Все ошибки глотает и логирует — монитор не падает, если база недоступна. |
| `backup_working_version/user_monitor_bot.py` | Мягкий импорт модуля; при `LISTENER_STATE_BACKEND=postgres` — слияние known chats из базы, запись партиции и членств, запись новых чатов/владельцев в фоне, подключение приёмника лид-событий. |
| `backup_working_version/monitor.py` | `process_message_from_subscriber` принимает `chat_id`, `listener`, `message_at`; `_emit_lead_event` вызывается на итогах `no_subscribers` / `blocked` / `sent` / `not_delivered`. Без приёмника — no-op (важно: файл смонтирован и в `bali-bot`). |
| `docker-compose.yml` | Монтирование `listener_state_pg.py` в `user-monitor`. |
| `.env.monitor.docker` | `LISTENER_STATE_BACKEND=postgres`. |

В `user_monitor_bot.py` есть незакоммиченные правки другого агента; мои вставки
лежат поверх. В ветке они сохранены патчами
`scripts/listener_sync/monitor_integration.patch` и
`scripts/listener_sync/monitor_lead_events.patch` (на устаревший `main` не
ложатся).

### Синк и миграции (`mvp2105/scripts/listener_sync/`)

- `models.py`, `migrations/` (Alembic, таблица версий в `monitoring`):
  `0001_listener_tables`, `0002_lead_metrics`.
- `sync.py` + `run_sync.sh` — cron каждые 10 минут:
  `*/10 * * * * .../scripts/listener_sync/run_sync.sh >> .../logs/cron.log 2>&1`.
  Сейчас `LISTENER_SYNC_CHATS=0` (чаты пишет монитор, синк обновляет только
  метаданные аккаунтов и журнал `listener_sync_runs`). Защита от урезанного
  снимка: при падении числа слушаемых чатов ниже 50% синк отказывается писать.
- `switch_backend.sh` — переключение режима монитора и откат (см. ниже).
- `rollback.sh` — удаление cron и схемы `monitoring` целиком.
- `.env` (локальный, 600, в git не попадает), `.venv/`, `logs/`.

### Таблицы `bali_bot.monitoring`

| Таблица | Содержимое |
|---|---|
| `listener_chats` | Чат, название, владелец-слушатель, mute, флаги источников. |
| `listener_accounts` | Аккаунты-слушатели без секретов (proxy только host:port). |
| `listener_memberships` | Аккаунт × чат, `is_muted`. Перезаписывается на каждом старте монитора. |
| `lead_events` | Лиды и их итог, `latency_ms`. |
| `listener_sync_runs` | Журнал запусков синка. |

Строки сессий и пароли прокси в базу не пишутся — они остаются только в
`data/listener_accounts.json`.

### Ops Admin (`/home/tovgrishkoff/internal-ops-admin`, не git-репозиторий)

- `app/db.py`: `listener_summary()`, `lead_metrics()`.
- `app/main.py`, `templates/dashboard.html`, `templates/leadhunter.html`.
- `scripts/run_container.sh IMAGE` — пересоздаёт контейнер с реальными
  параметрами запуска (README и `docker-compose.yml` в этом проекте с ними
  расходятся).

## Откат

Все варианты трогают только `bali-user-monitor` (простой ~2,5–3 мин на старте:
подключение 18 аккаунтов + разбор диалогов).

| Что откатить | Команда |
|---|---|
| Выключить работу монитора с базой (тот же код, только JSON) | `scripts/listener_sync/switch_backend.sh json` |
| Вернуть файлы монитора до метрик лидов | `switch_backend.sh restore backups/pre_lead_metrics_20261201T005015Z` |
| Вернуть файлы монитора до переключения на базу | `switch_backend.sh restore backups/pre_monitor_pg_switch_20261201T002303Z` |
| Убрать cron и схему `monitoring` | `scripts/listener_sync/rollback.sh` |
| Восстановить всю базу `bali_bot` | `rollback.sh --restore-db backups/pre_listener_pg_20261130T235236Z` |
| Вернуть дашборд до метрик лидов | `internal-ops-admin/scripts/run_container.sh internal-ops-admin:pre-lead-metrics-20261201T010141Z` |
| Вернуть дашборд до всех изменений | `internal-ops-admin/scripts/run_container.sh internal-ops-admin:pre-listener-pg-20261130T235236Z` |

`switch_backend.sh` после пересоздания контейнера сам ждёт строки
`Ingress worker#1 started` и печатает итог старта.

Бэкапы (`mvp2105/backups/`, права 700, внутри строки сессий):

- `pre_listener_pg_20261130T235236Z` — до всех изменений (07:52): дамп `bali_bot`,
  JSON монитора и сессия, crontab, исходники Ops Admin.
- `pre_monitor_pg_switch_20261201T002303Z` — перед переключением монитора (08:23).
- `pre_lead_metrics_20261201T005015Z` — перед метриками лидов (08:50).

## Проверено

- Модуль на копии схемы в одноразовом контейнере из образа монитора: база
  недоступна → откат на JSON без исключений; дозапись чатов, которые есть
  только в JSON; партиция в базе совпадает с JSON (3243); членства; лид-событие
  с корректной задержкой.
- Импорт настоящего `user_monitor_bot.py` в реальной конфигурации контейнера.
- Защита синка от урезанного снимка на живой базе.
- После каждого перезапуска: обработка сообщений идёт, ошибок нет, события
  лидов не теряются (сверено с `lead_payloads.json`).

Полезно знать: образ `mvp2105_user-monitor` объявляет `VOLUME` на каждый
файл приложения, поэтому `docker run` без всех привязок не стартует. Для
тестов использовать `docker-compose run --rm --no-deps -T ... user-monitor`
(Telethon при этом не поднимается, если подменить команду). Второй экземпляр
монитора с теми же сессиями запускать нельзя — `AuthKeyDuplicated`.

## Открытые вопросы и риски

1. Если кто-то заменит `user_monitor_bot.py` версией без моих вставок, монитор
   продолжит работать на JSON, но перестанет писать в базу, а cron чаты не
   обновляет (`LISTENER_SYNC_CHATS=0`). Признак — на дашборде перестают расти
   `lead_events`. Лечение: `switch_backend.sh json` (вернёт синк чатов) и заново
   применить патчи.
2. `lead_payloads.json` — это не журнал лидов, а кэш на 3000 записей для кнопки
   «спам»; название чата в нём есть только у старых записей. Для аналитики
   использовать `monitoring.lead_events`.
3. 19 лидов (из 539 за 13–14 ноября) пришли из чатов, которые 23 ноября
   отправили в mute как шум — стоит пересмотреть mute-список по данным.
4. Лиды из байк-чатов Бали первыми событиями ушли с `no_subscribers` —
   проверить сопоставление ниш/стран.
5. Не относится к этой задаче, но открыто:
   `DetachedInstanceError` в `telegram-bali-activity` — исправление внесено в
   `PIAR/telegram_promotion_system_bali/services/activity/story_viewer.py`
   (отдельная сессия через `SessionLocal.session_factory()`), но контейнер не
   перезапущен и правка не закоммичена (ветка другого агента). Применить:
   `docker restart telegram-bali-activity`.

## Обновление 1 декабря, 09:50 (UTC+8): бьюти-ниши

Причина, почему мало лидов по маникюру и ресницам, — три разрыва:

1. Подписчиков мало: на маникюр 6, на реснички 5, 8 из 10 подписок только на Бали.
   Лид из Паттайи с подходящей нишей не доходит, если подписчик не выбрал Таиланд.
2. Регулярки и словарь снайпера не знали уменьшительных и склоняемых форм
   («мастера по ресничкам», «ресничного мастера», «маникюршу», «гель лак»).
3. Подписки сохранялись под названием «Космеология» (его пишет сам бот), а монитор
   ищет «Косметология».

Что изменено (монитор перезапущен в 09:48 UTC+8, слушает с 09:51 UTC+8):

- `patterns.py`, `backup_working_version/ai_sniper.py`: основы слов для маникюра и ресниц.
  Регулярки проверены на 24 фразах спроса (все ловятся). Ложные срабатывания по продажам
  («маникюрный набор продам») регулярка не различает: их отсекает классификатор и фильтр спроса.
- `backup_working_version/monitor.py`:
  - сообщения с бьюти-регуляркой идут в AI даже без маркера намерения (`_beauty_niche_hit`);
  - алиас `Косметология` ↔ `Космеология` для поиска подписчиков (данные пользователей не трогались);
  - исход `no_subscribers` разделён на `no_subscribers_niche` и `no_subscribers_country`.
- Патч: `scripts/listener_sync/beauty_niches.patch` в ветке `cursor/listener-pg-sync-b59d`.

Откат: `scripts/listener_sync/switch_backend.sh restore backups/pre_beauty_niches_20261201T014647Z`
(восстанавливает `user_monitor_bot.py`, `monitor.py`, `listener_state_pg.py`, `docker-compose.yml`;
`patterns.py` и `ai_sniper.py` вернуть вручную из той же папки) и затем `switch_backend.sh restart`.

Не сделано: `bali-bot` использует тот же `patterns.py` и `monitor.py`, но не перезапущен —
подхватит при следующем рестарте. Название «Космеология» в `bot.py`, `ai_classifier.py`,
`ai_sniper.py` не переименовано, алиас его перекрывает.

## Следующий шаг

Через 3–7 дней накопления `lead_events` собрать план перераспределения:

1. Какие аккаунты вывести из чатов, где слушают 3+ аккаунта (оставить владельца
   и одного запасного) — освобождает 1000+ мест.
2. Какие чаты без лидов и с высоким шумом убрать.
3. Чем заполнить свободные места (~2900 у новых аккаунтов + освобождённые) —
   по странам и нишам, через `safe_join` с безопасными лимитами.
4. Переключение при отказе: если слушатель-владелец отвалился, его чаты
   забирают другие участники (сейчас они молчат до перезапуска).
5. Переавторизовать три аккаунта с `AuthKeyDuplicated`.

Полезные запросы:

```sql
-- лиды и задержка по слушателям за 7 дней
SELECT listener_name, count(*) leads,
       count(*) FILTER (WHERE outcome = 'sent') sent,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) / 1000 p50_s
FROM monitoring.lead_events
WHERE created_at > now() - interval '7 days'
GROUP BY 1 ORDER BY 2 DESC;

-- чаты, которые слушают 3+ аккаунта, и сколько лидов они дали
SELECT m.chat_id, c.title, count(*) listeners,
       (SELECT count(*) FROM monitoring.lead_events e
         WHERE e.chat_id = m.chat_id AND e.created_at > now() - interval '7 days') leads_7d
FROM monitoring.listener_memberships m
LEFT JOIN monitoring.listener_chats c USING (chat_id)
WHERE NOT m.is_muted
GROUP BY m.chat_id, c.title
HAVING count(*) >= 3
ORDER BY leads_7d, listeners DESC;
```
