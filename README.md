# Web → APK

Вставляєш URL → сервер збирає Android-застосунок з WebView на цей сайт → APK скачується автоматично.
## Локальний запуск

Запустіть `docker compose up -d --build` і відкрийте http://127.0.0.1:8080.
Цей приклад призначений для локальної роботи. Для зовнішнього доступу додайте HTTPS, контроль доступу та обмеження частоти запитів. Публічна копія не містить налаштувань Turnstile.

## Як збирається

1. `POST /api/build {"url": "..."}` ставить збірку в in-memory чергу (одна збірка за раз, максимум 10 у черзі).
2. Копія `android-template/` у `/tmp/web2apk/<id>/`, сервер читає сайт (назва, іконка); URL пишеться в `assets/config.json`, назва в `res/values/strings.xml`, іконка в `res/mipmap-*`.
3. `gradle --offline assembleRelease`. Залежності й build cache прогріті ще під час `docker build`, тому збірка займає 2–12 с.
4. `zipalign` + `apksigner` серверним ключем → `GET /api/build/<id>/download`.
5. Через 15 хв після завершення збірка видаляється.

Назва й іконка беруться з самого сайту ([server/siteinfo.py](server/siteinfo.py)):
назва — `application-name`, `apple-mobile-web-app-title`, manifest `short_name`/`name`, `og:site_name`, `<title>`;
іконка — найбільша PNG/ICO/JPEG/WebP з manifest, `apple-touch-icon`, `<link rel=icon>`, `/favicon.ico`
(maskable з manifest іде в adaptive icon як є, решта — по центру на фоні кольору краю іконки або білому).
SVG-іконки пропускаються. Сервер ходить тільки на публічні IP (без localhost/LAN/Docker-мережі).
Якщо сайт недоступний або блокує ботів — назва з домену (`example.com` → `Example`) і стандартний глобус. Package ID: `web2apk.generated.a<sha1(url)[:8]>`, тож той самий URL завжди дає той самий package і оновлює вже встановлений застосунок.

## Keystore

Створюється сам при першому старті у volume `web2apk_release` (`/release/web2apk.keystore` + `keystore.password`).
**Не видаляй цей volume** (`docker compose down -v`): з новим ключем перезібрані APK не встановляться поверх старих.
