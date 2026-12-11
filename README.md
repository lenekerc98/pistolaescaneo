# 🔫 Pistola Scanner (Modo Nube en Render + Modo Local Wi-Fi)

Convierte tu teléfono (Android o iPhone) en una **pistola lectora de códigos de barras (1D) y códigos QR (2D)** que escribe automáticamente donde tengas el cursor en Windows + `Enter` (Excel, sistemas POS, ERP, navegador, etc.).

---

## ☁️ Opción A: Usar en la Nube con Render (HTTPS oficial, sin alertas y con 4G/5G o Wi-Fi)

1. Sube este repositorio a tu cuenta de **GitHub**.
2. Entra a [Render.com](https://dashboard.render.com/) → **New +** → **Web Service** y selecciona tu repositorio:
   - **Runtime:** `Python 3`
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `python server.py`
   - **Instance Type:** `Free`
   - En **Environment Variables**, agrega:
     - `SCANNER_PIN` = elige una clave o PIN (por ejemplo `258012`)
3. Una vez desplegado en Render (ej. `https://pistola-scanner.onrender.com`), en tu PC con Windows abre **`PistolaReceptor.exe`** (o `Conectar_PC_a_Render.bat`) y déjalo abierto:
   - La primera vez te pedirá tu URL de Render y tu `SCANNER_PIN` (queda guardado).
   - Queda como servicio local en `http://127.0.0.1:47800`; el panel web lo detecta solo.
4. Abre `https://tu-app.onrender.com` en la PC: cada equipo recibe una **sala de 8 dígitos** (ej. `1234-5678`).
   Pulsa **🔗 Conectar a Excel** y escanea el QR con tu teléfono.
5. Desconectar: botón **⛔ Desconectar** (PC) o **✕** junto a cada teléfono/PC en el panel; en el teléfono, botón **⏻**.

### Publicar el instalador `PistolaReceptor.exe`
El panel ofrece el botón **⬇️ Descargar PistolaReceptor.exe**, que apunta a
`https://github.com/lenekerc98/pistolaescaneo/releases/latest/download/PistolaReceptor.exe`.
Para que funcione, crea un Release en GitHub (**Releases → Draft a new release**) y adjunta `PistolaReceptor.exe` con ese nombre exacto.

> Windows SmartScreen puede mostrar "Windows protegió su PC" la primera vez (ejecutable sin firma comercial): **Más información → Ejecutar de todas formas**.

Para recompilarlo: `.venv\Scripts\python.exe -m PyInstaller --onefile --console --name PistolaReceptor receptor_pc.py`

---

## 📶 Opción B: Usar en Red Local Wi-Fi (100% sin internet)

1. Haz doble clic en **`Iniciar_Pistola_Scanner.bat`**.
2. Abre `http://localhost:8080`, escanea el QR con tu teléfono en el mismo Wi-Fi y listo.
