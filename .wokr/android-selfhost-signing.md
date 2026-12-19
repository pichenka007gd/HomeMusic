# Собственная подпись HomeMusic — 2026-12-16

1. Опубликованный APK `app.homemusic` нельзя зарегистрировать повторно с той же подписью в Google OAuth этого сервера. Собрать отдельную release-сборку `app.homemusic.selfhost`. Публичный APK и настройки работающего Хаба не менять.
2. Использовать отдельный PKCS#12 `android/keystore/selfhost-release.p12`, alias `homemusic-selfhost`, параметры в `android/keystore.properties`. Пути исключены из Git, оба файла имеют режим `0600`. Для следующих обновлений использовать этот же ключ; хранить резервную копию обоих файлов вне репозитория.
3. Создан сертификат SHA‑1 `F1:3E:20:39:A0:7B:77:E4:FF:1B:07:E0:31:1F:5E:E7:AD:D7:9F:67`. Пользователь добавляет сочетание пакета и сертификата в Android OAuth-клиент в том же проекте, что и действующий Web-клиент Хаба.
4. Собрать `:app:assembleHomemusicRelease` с JDK 21 и SDK Build Tools 36.1.0, проверить универсальный APK через `aapt dump badging` и `apksigner verify --verbose --print-certs`, сверить SHA‑1 с хранилищем. Устройство к ADB не подключено; установка и живой Google-вход требуют телефона.

## Новая пара по уточнению пользователя

- Первая локальная сборка прошла (`assembleHomemusicRelease`, 8 м 52 с), не публиковалась. Пользователь уточнил: владелец подписи `pichenka007gd` и отдельное имя пакета с префиксом `com`. Для итоговой сборки выбран `com.pichenka007gd.homemusic`. Исходные авторские кредиты не меняются.
- Новый сертификат `CN=pichenka007gd, O=HomeMusic`, SHA‑1 `0A:5A:E2:54:BE:73:D8:29:94:89:EC:24:2B:80:7B:A5:5C:B8:F3:9A`, `android/keystore/pichenka007gd-release.p12`. Старый ключ и его настройки сохранены отдельно. Пакет задаётся локальным `android/homemusic.properties`, поддерживается и Gradle-флаг `-PhmApplicationId`.

Итог: `:app:assembleHomemusicRelease --offline` прошло за 2 м 2 с. Универсальный APK `.agent-work/selfhost-apk/HomeMusic-pichenka007gd.apk` (15 056 701 байт, `versionName=1.0.0`, `versionCode=1`): `aapt` подтвердил `com.pichenka007gd.homemusic`, `apksigner` — подпись V2, одного подписанта и ожидаемый SHA‑1. SHA‑256 APK: `539fd6f3a8f5f80a357b4faa6bcd7e0a880ea7616c951cfc26b0e619327c1ebb`. Публичный канал обновлений не менялся.
