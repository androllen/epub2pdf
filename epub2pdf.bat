@echo off
chcp 65001 >nul
setlocal EnableExtensions
if "%~1"=="" (
  echo EPUB to PDF Converter
  echo.
  echo Drag and drop one or more .epub files onto this .bat file.
  echo Or run: epub2pdf.bat "book.epub"
  echo.
  pause
  exit /b 0
)
python "%~dp0epub2pdf.py" %*
echo.
pause
exit /b %ERRORLEVEL%
