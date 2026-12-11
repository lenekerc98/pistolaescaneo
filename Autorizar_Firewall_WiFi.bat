@echo off
chcp 65001 >nul
title Autorizar Firewall Wi-Fi — Pistola Scanner
echo Solicitando permiso de Administrador para habilitar los puertos locales 8080 y 8443 en Windows Firewall...
powershell -NoProfile -Command "Start-Process cmd.exe -ArgumentList '/c netsh advfirewall firewall delete rule name=\"Pistola Scanner Wi-Fi\" >nul 2>&1 & netsh advfirewall firewall add rule name=\"Pistola Scanner Wi-Fi\" dir=in action=allow protocol=TCP localport=8080,8443 profile=any & echo. & echo Regla aplicada correctamente. Ya puedes conectar tu telefono por Wi-Fi. & timeout /t 3' -Verb RunAs"
