TEX = xelatex -interaction=nonstopmode -halt-on-error
SLIDES = $(wildcard slides/*.tex)
SCREENSHOTS = $(wildcard screenshots/*.png)

.PHONY: all preview clean

all: main.pdf

main.pdf: main.tex theme.tex authors.tex $(SLIDES) $(SCREENSHOTS)
	$(TEX) main.tex
	$(TEX) main.tex

preview: main.pdf
	mkdir -p preview
	pdftoppm -png -r 150 main.pdf preview/slide

clean:
	rm -rf main.aux main.log main.nav main.out main.snm main.toc main.vrb preview
