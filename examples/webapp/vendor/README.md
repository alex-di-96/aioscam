# Сторонние библиотеки демо-страниц

Third-party libraries used by the demo pages, served from the bot's own host.

| Файл | Библиотека | Версия | Откуда | SHA-256 |
|---|---|---|---|---|
| `chart.umd.min.js` | [Chart.js](https://www.chartjs.org) | 4.6.1 | npm `chart.js@4.6.1`, `dist/chart.umd.min.js` | `87364cc2b2a76a6684929e7d6b80b18a897794db38400caff1fcf1791c6925d2` |
| `vue.global.prod.js` | [Vue](https://vuejs.org) | 3.5.45 | npm `vue@3.5.45`, `dist/vue.global.prod.js` | `0287592e25a077b6190b721db9903d253d936778dab50cbde0d6010c1f51d262` |

Обе библиотеки распространяются по лицензии MIT: `LICENSE-chartjs.md`, `LICENSE-vue.txt`.
Файлы не изменены — это байт-в-байт содержимое пакетов npm; архивы пакетов сверены
с контрольной суммой из реестра npm (`dist.integrity`).

## Почему файлы лежат здесь, а не грузятся с CDN

Скрипт, подключённый к странице мини-приложения, исполняется с её правами: видит
`initData`, ключ сессии и всё, что страница показывает пользователю. Библиотека с чужого
адреса — это доверие к этому адресу при каждом открытии, а плавающая ссылка вида
`chart.js@4` ещё и меняет код без вашего участия. Локальная копия фиксирует проверенную
версию и не зависит от доступности CDN из сети пользователя.

Единственный внешний скрипт страниц — официальный мост MAX
(`https://st.max.ru/js/max-web-app.js`): его требует платформа, версии у него нет.

## Как обновить

```bash
npm pack chart.js@<версия>        # npm сверяет архив с контрольной суммой реестра
tar -xzf chart.js-<версия>.tgz package/dist/chart.umd.min.js
sha256sum package/dist/chart.umd.min.js
```

Замените файл, обновите версию и SHA-256 в таблице выше — тест
`tests/test_webapp_demo_delivery.py::test_vendored_libraries_match_the_recorded_checksums`
сверяет файлы с этой таблицей. Для Vue — то же с `vue@<версия>` и
`package/dist/vue.global.prod.js`.
