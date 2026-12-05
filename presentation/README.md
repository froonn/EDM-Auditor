# Презентация курсового проекта EDM-Auditor

Минималистичная академическая презентация в LaTeX Beamer (`16:9`, `XeLaTeX`, `Montserrat`),
подготовленная по сценарию защиты [`docs/presentation-script.md`](../docs/presentation-script.md)
(18 слайдов, ветка `coursework`).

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

Все используемые кадры уже скопированы из `docs/screenshots/` (`1920 × 924`, PNG):

| Файл | Слайд | Что показано в кадре |
|---|---|---|
| `screenshots/audit.png` | 11 | Двухпанельный экран аудита: текст документа с подсветкой нарушений и карточка с нормой, пояснением и рекомендацией |
| `screenshots/rule-edit.png` | 12 | Редактор параметров правила: тип проверки, критичность, цитата исходной нормы и применимость к типам документов |
| `screenshots/documents.png` | 13 | Реестр документов: область загрузки файлов, определённые типы и сводка последнего аудита по критичности |
| `screenshots/report-html-findings.png` | 14 | Детализация автономного HTML-отчёта по соглашению о дистанционной работе (2 нарушения высокой критичности и выполненное правило) |

Дополнительно в `screenshots/` сохранены `rules.png`, `legal-act.png` и `report-html-summary.png` — при
необходимости их можно быстро подставить в любой слайд через макрос `\fullscreenshot`.
