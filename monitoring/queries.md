# Запросы для демонстрации

Выберите интервал прогона по полям `started_at` и `finished_at` в JSON и оставьте точки до и после нагрузки. Для двухсекундного scrape окно `[20s]` даёт несколько отсчётов. Стратегии запускаются последовательно на тех же двух targets. Если окно пересекает перезапуск, рассматривайте прогоны по отдельности.

| Что смотрим | PromQL |
|---|---|
| Сбор метрик по двум репликам | `up{job="previews"}` |
| Успешные HTTP-ответы и ошибки в секунду | `sum by (status) (rate(preview_http_requests_total[20s]))` |
| Попадания и промахи кеша в секунду | `sum by (outcome) (rate(preview_cache_lookups_total[20s]))` |
| Фактические запуски Pillow в секунду | `sum(rate(preview_renders_total[20s]))` |
| p95 ожидания слота обработки | `histogram_quantile(0.95, sum by (le) (rate(preview_queue_seconds_bucket[20s])))` |
| p95 самого рендера | `histogram_quantile(0.95, sum by (le) (rate(preview_render_seconds_bucket[20s])))` |
| p95 для всех успешных HTTP-ответов | `histogram_quantile(0.95, sum by (le) (rate(preview_http_seconds_bucket{status="200"}[20s])))` |
| Доля успешных ответов быстрее либо ровно за 750 мс | `sum(rate(preview_http_seconds_bucket{status="200",le="0.75"}[20s])) / sum(rate(preview_http_seconds_count{status="200"}[20s]))` |

При нулевом трафике квантиль и отношение могут давать `NaN`. p95 из бакетов приблизительный. Точный для конкретного прогона p95 успешных ответов считают отдельно для популярного и фонового трафика по сырым клиентским замерам в JSON. Ошибки считаются отдельно. Время фонового трафика помогает оценить влияние всплеска на другие изображения. Логи `docker compose logs preview-a preview-b` показывают, какие изображения реально обрабатывались.
