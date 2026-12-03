# Метрики сервера (SQLite)

Сборщик работает на хосте Synapse раз в минуту без дополнительных Python-пакетов.
Он читает /proc, использование выбранных файловых систем и SQLite через mode=ro,
с query_only и лимитом SQL в две секунды. Панель читает только атомарный JSON.
Не монтируйте базу Synapse или Docker socket в панель.

## Установка

Команды выполняются на сервере после обновления кода в /opt/element_admin.
Сначала найдите database.args.database в конфигурации Synapse и проверьте
имя пользователя его systemd-сервиса (`systemctl show matrix-synapse -p User`).
Ниже используется matrix-synapse. При другом имени измените User в unit.

```sh
cd /opt/element_admin
sudo install -d /usr/local/lib/element-admin
sudo install -m 644 scripts/collect_metrics.py /usr/local/lib/element-admin/
sudo install -m 644 scripts/element-admin-metrics.service scripts/element-admin-metrics.timer /etc/systemd/system/
sudo install -d -o matrix-synapse -g matrix-synapse /var/lib/element-admin-metrics
sudo install -d -o matrix-synapse -g matrix-synapse /var/lib/element-admin-metrics/public
sudoedit /etc/element-admin-metrics.env
```

Содержимое файла (путь SQLite замените фактическим):

```ini
SYNAPSE_SQLITE_PATH=/var/lib/matrix-synapse/homeserver.db
METRICS_STATE_DIR=/var/lib/element-admin-metrics
METRICS_EXPORT_DIR=/var/lib/element-admin-metrics/public
METRICS_MOUNTS=/
```

METRICS_MOUNTS — пути файловых систем через запятую, например /,/mnt/data.
Показывается занятое место всей файловой системы, включая медиа и другие файлы.
Размер базы включает основной файл и WAL, без отдельного обхода медиахранилища.
Пользователь службы должен уже иметь права чтения SQLite и её WAL/SHM.
Не меняйте права всей базы на общедоступные. Сборщик не использует immutable,
чтобы не пропустить актуальные изменения WAL.

В /opt/element_admin/.env добавьте:

```ini
HOST_METRICS_DIR=/var/lib/element-admin-metrics/public
HOST_METRICS_FILE=/app/host-metrics/dashboard.json
```

```sh
sudo systemctl daemon-reload
sudo systemctl start element-admin-metrics.service
sudo systemctl enable --now element-admin-metrics.timer
sudo systemctl status element-admin-metrics.service --no-pager
sudo journalctl -u element-admin-metrics.service -n 20 --no-pager
docker compose up -d --build
```

Откройте /diagnostics. Первое измерение CPU появится со второго запуска.
Данные старше трёх минут считаются недоступными. История ресурсов хранится 24 часа.
При ошибке чтения Synapse ресурсы продолжают обновляться, таблицы активности скрыты.

## Как считается активность

По 5000 строк events за запуск, по индексу stream_ordering. Первая загрузка
проходит всю историю постепенно; до завершения панель показывает предупреждение.
Для больших баз можно вручную запускать oneshot повторно после завершения
предыдущего запуска. История из 30 дней хранится в отдельной БД сборщика;
тела событий, пароли и токены не копируются. Список локальных пользователей
берётся из users. Отбираются m.room.message и m.room.encrypted по origin_server_ts.
Это счётчик событий, включая возможные правки и зашифрованные служебные действия,
а не количество уникальных сообщений. События с будущей датой исключаются.
Новые исторические события с отрицательным stream_ordering, добавленные
после прохода курсора, не учитываются. Удалённые/отредактированные на сервере
события не пересчитываются задним числом. Данные не подходят для биллинга.

После восстановления/замены файла SQLite сборщик сбрасывает курсор и повторяет
загрузку. Для принудительного пересчёта остановите timer, удалите только
/var/lib/element-admin-metrics/state.sqlite3 и снова запустите службу/timer.
Не удаляйте файлы Synapse. Для PostgreSQL понадобится другой адаптер.

## Автоматическая установка

При доступном sudo без пароля Deploy запускает
`sudo -n python3 scripts/install_metrics.py` перед пересозданием
контейнера. Нужен root или sudo без пароля у пользователя деплоя. Скрипт определяет
User, PID и --config-path работающего matrix-synapse.service; читает YAML через
интерпретатор Synapse, не выводя конфигурацию или секреты. При неизвестной
конфигурации останавливается. Сохраняет существующие mountpoints, делает
.env.before-metrics перед первым изменением .env, проверяет чтение SQLite и
экспорт в контейнере. Synapse не перезапускается. Для отключения:
`sudo systemctl disable --now element-admin-metrics.timer`.

Если у деплой-пользователя нет sudo без пароля, обычный деплой продолжается.
Установите сборщик один раз из root-сессии:

```sh
cd /opt/element_admin
python3 scripts/install_metrics.py
docker compose up -d --wait
```

Настраивать NOPASSWD для всего Python не требуется. После установки обновления
панели продолжат использовать существующий экспорт. При изменении сборщика
обновите его повторным запуском установщика от root.
