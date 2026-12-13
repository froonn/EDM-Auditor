TEX = pdflatex -interaction=nonstopmode -halt-on-error
BIBTEX = bibtex
TARGET = cource_report

ROOT_TEX = preamble.tex description.tex references.tex table_of_contents.tex
COURCE_TEX = $(wildcard cource/*.tex)
SECTIONS = $(wildcard sections/*.tex)
COMMON = $(wildcard common/*.tex)
BIB = $(wildcard biblio/*.bib biblio/*.bst)
DIAGRAMS = $(wildcard diagrams/*.png)
PICTURES = $(wildcard picture/*.png)

.PHONY: all preview clean

all: $(TARGET).pdf

$(TARGET).pdf: $(ROOT_TEX) $(COURCE_TEX) $(SECTIONS) $(COMMON) $(BIB) $(DIAGRAMS) $(PICTURES)
	$(TEX) cource/$(TARGET).tex
	$(BIBTEX) $(TARGET)
	$(TEX) cource/$(TARGET).tex
	$(TEX) cource/$(TARGET).tex

preview: $(TARGET).pdf
	mkdir -p preview
	pdftoppm -png -r 150 $(TARGET).pdf preview/page

clean:
	rm -rf $(TARGET).aux $(TARGET).bbl $(TARGET).blg $(TARGET).log $(TARGET).out $(TARGET).toc missfont.log preview
