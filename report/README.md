# Пояснительная записка к курсовому проекту EDM-Auditor

Исходники пояснительной записки к курсовому проекту по системе **EDM-Auditor** в формате LaTeX
(`pdflatex` + `bibtex`, 47 страниц, ветка `coursework`).

## Сборка

Требуются `pdflatex` и `bibtex` (для генерации превью страниц — `pdftoppm`).

```bash
cd report
make           # pdflatex + bibtex + два прохода pdflatex -> cource_report.pdf
make preview   # рендер страниц в preview/page-*.png (150 DPI)
make clean     # очистка временных файлов сборки и папки preview/
```

## Структура

- [`cource/cource_report.tex`](cource/cource_report.tex) — главный файл документа (`cource_title.tex`, `course_task.tex`);
- `sections/` — разделы записки (`reduction.tex`, `intro.tex`, `sec_analysis.tex`, `sec_designing.tex`, `sec_development.tex`, `final.tex`);
- `biblio/` — список источников (`othercites.bib`) и стили ГОСТ;
- `diagrams/` — исходники PlantUML (`*.puml`) и отрендеренные схемы (`*.png`);
- `picture/` — скриншоты интерфейса и HTML-отчёта (`*.png`).
