# Развёртывание и резервные копии

[← LetsApply](../README.md)

- [Запуск в Docker Compose](#запуск-в-docker-compose)
- [Подготовка машины](#подготовка-машины)
- [Копии и восстановление](#копии-и-восстановление)
- [VPS с ручной разблокировкой LUKS](#vps-с-ручной-разблокировкой-luks)

## Запуск в Docker Compose

Для проверки сборки без токена и рабочей базы запусти Docker и выполни
`.venv/bin/python scripts/check_container.py`. Скрипт создаёт временный
проект, проверяет содержимое образа, демо, перенос базы между контейнерами,
шифрование, восстановление и удаление. Для загрузки образов и зависимостей
нужна сеть. У тестовых контейнеров сеть отключена.
[GitHub Actions](../.github/workflows/check.yml) при push и pull request запускает
те же проверки, `make check` и `make demo` без рабочих секретов.

## Подготовка машины

Один экземпляр на один токен, локальный диск и один владелец на базу.
Останови прежний polling перед запуском. Для личных данных нужен **зашифрованный
том** для конфигурации, SQLite, WAL, временных файлов восстановления и
отдельное защищённое хранилище ключа. Сам SQLite здесь хранит открытый текст.
Compose монтирует каталоги хоста и не включает шифрование диска. До запуска
проверь шифрование и доступ после перезагрузки, права владельца, часы,
TLS Telegram и источников на конкретной машине. Избегай сетевой ФС для WAL.

Пример для непривилегированного пользователя Linux или macOS. Запускай
команды из корня проекта. Повторяй экспорты в новой оболочке и в задании
резервного копирования. Без них контейнеры используют UID и GID 10001.
Укажи защищённые пути на своей машине. Каталоги ниже подходят для репетиции.

~~~sh
umask 077
export APP_UID="$(id -u)" APP_GID="$(id -g)"
export APP_HOME="$PWD/private" BACKUP_DIR="$PWD/backups" KEY_DIR="$PWD/secrets"
mkdir -p "$APP_HOME/config" "$APP_HOME/data" "$APP_HOME/restore" "$BACKUP_DIR" "$KEY_DIR"
chmod 700 "$APP_HOME" "$APP_HOME/config" "$APP_HOME/data" "$APP_HOME/restore" "$BACKUP_DIR" "$KEY_DIR"
cp -n .env.example "$APP_HOME/config/.env"
cp -n profile.example.yaml "$APP_HOME/config/profile.yaml"
docker compose --profile maintenance config --quiet
docker compose build bot
~~~

В редакторе заполни `$APP_HOME/config/.env` по [инструкции для Telegram](usage.md#проверка-в-telegram)
и проверь `profile.yaml`. Дополнительный `feeds.yaml` можно положить рядом.
Оставь файлам права 600. Не помещай ключ резервной копии в каталог конфигурации.
Токен и профиль монтируются только для чтения. В Docker используется
`$APP_HOME/data/lets_apply.sqlite`, у `make run` отдельная база в `./data`.
Чтобы перенести существующие данные, используй проверенную копию.
При отсутствии профиля действует учебный пример.

~~~sh
docker compose up -d
docker compose ps
docker compose logs --tail 30 bot
~~~

После запуска проверь `/settings`, `/sources`, учебную закладку и напоминание.
После `docker compose restart bot` проверь их снова. Для остановки выполни
`docker compose stop bot`. Данные остаются в каталоге хоста. При обновлении
сначала сделай и проверь копию, затем выполни `docker compose up -d --build`.
Миграции применяются автоматически до polling.

Бот работает без root и входящих портов. Корневая ФС контейнера доступна
только для чтения. Журнал ограничен тремя файлами по 2 МБ. При сбоях
записываются уровень и компонент, без текстов исключений, запросов, ссылок,
токенов, ID и заказов. Для диагностики обходов открой `/sources`.

## Копии и восстановление

Один раз создай ключ в отдельном защищённом каталоге `KEY_DIR`, сохрани его
резервный экземпляр отдельно от архивов. Повторная генерация поверх файла
запрещена. Без исходного ключа расшифровать копию не получится.

~~~sh
docker compose run --rm backup keygen
docker compose run --rm backup create
~~~

Команда `create` печатает имя архива. Она читает базу через
[SQLite Backup API](https://sqlite.org/backup.html), включая подтверждённые
изменения из WAL, проверяет целостность и внешние ключи, шифрует снимок
[Fernet](https://cryptography.io/en/latest/fernet/) и публикует готовый файл
в `BACKUP_DIR`. Снимок и зашифрованные байты должны помещаться в память.
Служебный контейнер работает без сети и доступа к конфигурации бота. База
открывается с `mode=ro`, каталогу нужны права на создание
[служебных файлов WAL](https://sqlite.org/wal.html#read_only_databases).
Копирование одного файла работающей SQLite может потерять изменения.

На сервере настрой ежедневный запуск `docker compose run --rm -T backup create`
с проверкой кода возврата. При каждом запуске удаляются только архивы
`lets_apply-…Z.fernet` этой программы возрастом от 7 суток по времени изменения.
После `/delete_my_data` очистка продолжается при запуске команды, новая копия
не создаётся до `/start`. Отдельная очистка — `docker compose run --rm backup prune`.
Сам Compose расписание не устанавливает. Проверь сроки и на внешнем хранилище.

Для проверки восстановления задай переменной `ARCHIVE` имя файла из вывода
`create`. Сервис расшифровывает снимок в пустой каталог `$APP_HOME/restore`,
проверяет целостность и внешние ключи, отказывается заменять существующие
файлы. Файлы конфигурации в копию SQLite не входят. Для возврата к копии
проверь дату, владельца и отсутствие более позднего удаления. Убедись, что
каталог `data.previous` свободен. Останови бота и задания копирования.

~~~sh
docker compose stop bot
docker compose run --rm backup restore "backups/$ARCHIVE"
~~~

Только после успешной проверки и решения вернуться к снимку замени каталог
целиком, чтобы не смешать старые файлы WAL с восстановленной базой.

~~~sh
test ! -e "$APP_HOME/data.previous" &&
  mv "$APP_HOME/data" "$APP_HOME/data.previous" &&
  mv "$APP_HOME/restore" "$APP_HOME/data" &&
  mkdir -m 700 "$APP_HOME/restore" &&
  docker compose up -d --force-recreate bot
~~~

Открой свежие `/today`, `/saved`, `/applications` и `/sources`. Сверь изменения
после снимка вручную. Кнопки в сообщениях до восстановления устаревают.
Выполнявшиеся отправки и уже наступившие задания из копии получают
`unknown`, чтобы избежать повтора. При необходимости назначь новый срок.
Будущие задания сохраняют расписание. После проверки убери старый каталог
и временные копии с учётом срока хранения. При ошибке останови процесс и
верни прежний каталог целиком. Для локального запуска доступны те же команды
через `.venv/bin/python -m lets_apply.backup` с каталогами `data`, `backups`,
`secrets` и `restore` относительно текущего каталога.

## VPS с ручной разблокировкой LUKS

В [deploy](../deploy) лежат файлы для Linux с systemd, Docker Compose и
отдельным томом LUKS2. После каждой перезагрузки сервера выполни на
доверенной машине из корня проекта следующую команду. Замени `HOST`
адресом своего VPS с заранее проверенным ключом SSH.

~~~sh
ssh -T -o StrictHostKeyChecking=yes root@HOST /usr/local/sbin/lets-apply-up < secrets/vps-luks.key
~~~

До разблокировки бот и таймер копирования не работают. Docker при старте
может показать `Exited (127)`, если каталоги на томе ещё недоступны.
Команда выше передаёт ключ через
[стандартный ввод cryptsetup](https://man7.org/linux/man-pages/man8/cryptsetup-open.8.html),
проверяет источник монтирования и наличие настроек, запускает готовый
образ и таймер. Повторный запуск допустим. Проверь `/sources` и `/today`.
Пока работает VPS, не запускай `make run` с тем же токеном.

**Что должно быть подготовлено на сервере**

- Код и Compose в `/opt/lets-apply`, образ `lets-apply-bot:local`.
  В `/opt/lets-apply/.env` только пути и идентификаторы из
  [compose.env.example](../deploy/compose.env.example). Токен туда не клади.
- Файл LUKS2 `/var/lib/lets-apply/private.luks` с ext4 внутри.
  Устройство `/dev/mapper/lets-apply` монтируется в `/srv/lets-apply`.
  Оставь точку монтирования пустой под томом. Создавай каталоги только
  после проверки монтирования. Внутри нужны `config` с `.env` и
  `profile.yaml`, `data`, `restore`, `secrets` с отдельным `backup.key`.
  Каталог для зашифрованных архивов — `/var/lib/lets-apply/backups`.
  Владелец этих пяти каталогов и их содержимого — 10001:10001,
  права каталогов 700, файлов 600. Ключ разблокировки храни вне сервера.
- На доверенной машине держи оба ключа в защищённом месте. Потеря
  единственного ключа LUKS лишит доступа к тому. Архивы на том же VPS
  помогают при повреждении базы, но будут потеряны вместе с сервером.

Если с VPS не удаётся скачать зависимости, для сервера x86_64 можно
собрать образ на доверенной машине и передать его по SSH без публикации.
Выполняй из корня проекта. Сравни идентификаторы образа в выводе.

~~~sh
docker buildx build --platform linux/amd64 --load -t lets-apply:amd64 .
docker image inspect lets-apply:amd64 --format '{{.Architecture}} {{.Id}}'
docker image save lets-apply:amd64 | gzip -1 | ssh -T -o StrictHostKeyChecking=yes root@HOST 'docker load'
ssh -T -o StrictHostKeyChecking=yes root@HOST 'docker image inspect lets-apply:amd64 --format "{{.Architecture}} {{.Id}}"'
~~~

После сверки на VPS выполни `docker tag lets-apply:amd64 lets-apply-bot:local`.
Установи файлы из корня проекта на VPS от root после подготовки тома,
конфигурации и образа. Сначала останови прежний polling. Следующие команды
предназначены для первой установки в отдельный каталог без рабочего `.env`.

~~~sh
install -m 600 deploy/compose.env.example /opt/lets-apply/.env
install -m 700 deploy/lets-apply-up /usr/local/sbin/
install -m 644 deploy/lets-apply-backup.service deploy/lets-apply-backup.timer /etc/systemd/system/
systemctl daemon-reload
systemd-analyze verify lets-apply-backup.service lets-apply-backup.timer
~~~

После запуска с доверенной машины проверь первую копию вручную на VPS.
Таймер запускается вместе с ботом командой разблокировки. Ежедневный
запуск назначен на 01:00 UTC (04:00 МСК). Если время пропущено, при
следующей активации [таймер с Persistent=true](https://man7.org/linux/man-pages/man5/systemd.timer.5.html)
выполнит пропущенное задание один раз.

~~~sh
cd /opt/lets-apply
docker compose ps
systemctl start lets-apply-backup.service
systemctl list-timers lets-apply-backup.timer
systemctl show lets-apply-backup.service -p Result -p ExecMainStatus
journalctl -u lets-apply-backup.service -n 15 --no-pager
df -h /srv/lets-apply /var/lib/lets-apply
~~~

При ошибке служба перейдёт в состояние `failed`. Внешнего оповещения
нет. Сверяй время и имя последнего архива в журнале. Проверь
восстановление по инструкции выше, сохраняя рабочий каталог `data`.
Перед заменой базы останови таймер через
`systemctl stop lets-apply-backup.timer` и дождись завершения службы.
После восстановления снова запусти команду разблокировки.
