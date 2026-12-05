# Презентация курсового проекта EDM-Auditor

Минималистичная академическая презентация в LaTeX Beamer (`16:9`, `XeLaTeX`, `Montserrat`),
подготовленная по сценарию защиты [`docs/presentation-script.md`](../docs/presentation-script.md)
и результатам аудита [`docs/PRESENTATION_AUDIT.md`](../docs/PRESENTATION_AUDIT.md)
(25 слайдов, ветка `coursework`).

## Сборка

Требуются `xelatex`, шрифты `Montserrat` и `Liberation Mono`, а для генерации превью — `pdftoppm`.

```bash
cd presentation
make           # два прохода XeLaTeX -> main.pdf
make preview   # рендер страниц в preview/slide-*.png (150 DPI)
make clean     # очистка временных файлов TeX и папки preview/
```

## Авторы

Фамилии и инициалы участников вынесены в [`authors.tex`](authors.tex) (`\authorOne`, `\authorTwo`,
`\authorThree`). После редактирования выполните `make`.

## Скриншоты (`screenshots/`)

Все 7 скриншотов скопированы из `docs/screenshots/` (`1920 × 924`, PNG) и отображаются в формате
«1 скриншот = 1 слайд»:

| Файл | Слайд | Что показано в кадре |
|---|---|---|
| `screenshots/legal-act.png` | 14 | Карточка НПА: исходный текст, диагностика извлечения и список правил |
| `screenshots/rules.png` | 15 | Каталог правил: 8 правил по 3 НПА, серверные фильтры и быстрые переключатели |
| `screenshots/rule-edit.png` | 16 | Редактор параметров правила: тип, пороги, критичность, цитата нормы и применимость |
| `screenshots/documents.png` | 17 | Реестр документов: загрузка перетаскиванием, типы и сводка последнего аудита |
| `screenshots/audit.png` | 18 | Двухпанельный экран аудита: подсветка нарушений в тексте и карточка с нормой |
| `screenshots/report-html-summary.png` | 19 | Автономный HTML-отчёт: сводка по критичности, вывод модели и пронумерованный текст |
| `screenshots/report-html-findings.png` | 20 | Автономный HTML-отчёт: детализация карточек нарушений и выполненные правила |
