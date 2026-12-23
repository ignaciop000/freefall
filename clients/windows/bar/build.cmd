@echo off
rem Builds FreefallBar.exe with the C# compiler that ships with Windows (.NET Framework 4).
rem The folder to write it to can be given; the default is this one.
setlocal
set "FW=%WINDIR%\Microsoft.NET\Framework64\v4.0.30319"
set "OUT=%~1"
if not defined OUT set "OUT=%~dp0."
"%FW%\csc.exe" /nologo /warnaserror+ /target:winexe /platform:x64 /optimize+ /codepage:65001 /win32icon:"%~dp0Freefall.ico" /out:"%OUT%\FreefallBar.exe" /lib:"%FW%\WPF" /r:PresentationFramework.dll /r:PresentationCore.dll /r:WindowsBase.dll /r:"%FW%\System.Xaml.dll" /r:System.Web.Extensions.dll /r:System.Drawing.dll /r:System.Windows.Forms.dll "%~dp0FreefallBar.cs"
