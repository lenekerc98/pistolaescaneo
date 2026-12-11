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
3. Una vez desplegado en Render (ej. `https://pistola-scanner.onrender.com`), en tu PC con Windows haz doble clic en **`Conectar_PC_a_Render.bat`**:
   - La primera vez te pedirá pegar tu URL de Render y tu `SCANNER_PIN` (queda guardado para las siguientes veces).
4. Escanea el código QR desde `https://tu-app.onrender.com` con tu teléfono y empieza a disparar.

---

## 📶 Opción B: Usar en Red Local Wi-Fi (100% sin internet)

1. Haz doble clic en **`Iniciar_Pistola_Scanner.bat`**.
2. Abre `http://localhost:8080`, escanea el QR con tu teléfono en el mismo Wi-Fi y listo.
