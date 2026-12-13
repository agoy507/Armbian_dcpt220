# Brother DCP-T220 di Armbian: Print Server dan Web Scanner

Dokumen ini menjelaskan setup printer dan scanner Brother DCP-T220 di server Armbian, cara memakainya dan cara merawatnya. Isinya dibatasi pada hal yang sudah diperiksa di server. Bagian yang belum terverifikasi ditandai jelas di bagian "Status verifikasi".

## 1. Ringkasan

| Item | Nilai |
|---|---|
| Server | `armbian` (Ubuntu 20.04.6 LTS `focal`, `aarch64`) |
| IP LAN (`wlan0`) | `10.0.0.27` |
| IP Tailscale | `100.98.108.40` |
| Login admin | SSH sebagai `root` (password disimpan pemilik, tidak ditulis di sini) |
| Printer/scanner | Brother DCP-T220, USB ID `04f9:0474`, tersambung USB ke server |
| Antrean cetak | `DCPT220` (driver Brother `dcpt220pdrv`), satu-satunya antrean |
| Web scanner | `http://10.0.0.27:8080` (juga `http://armbian.local:8080`, `http://100.98.108.40:8080`) |

## 2. Arsitektur

```
Printer USB (04f9:0474)
   |
ipp-usb  (daemon, 127.0.0.1/::1 port 60000, hanya loopback)
   |-- /ipp/print      <-- CUPS antrean DCPT220 (ipp://localhost:60000/ipp/print)
   |-- /eSCL/...       <-- sane-airscan (scanimage)  <-- scanserver (web, port 8080)

CUPS (port 631, HTTP dan HTTPS/IPPS) + Avahi (mDNS)
   --> iPhone (AirPrint), Android (Mopria / Default Print Service), Windows, macOS, Linux
```

Prinsipnya:
- Hanya `ipp-usb` yang memegang USB. `ipp-usb` dibiarkan `interface = loopback`, jadi port `60000` tidak terbuka ke jaringan.
- Semua klien jaringan mencetak lewat CUPS (port `631`). Endpoint mentah `ipp-usb` tidak mengiklankan `image/urf` atau `application/pdf`, sehingga tidak cocok untuk AirPrint.
- Scanner dipakai lewat protokol eSCL: `ipp-usb` meneruskan eSCL ke printer, `sane-airscan` menjadikannya perangkat SANE, dan web scanner memanggil `scanimage`.

## 3. Komponen dan lokasi file

### 3.1 ipp-usb
- Binary: `/sbin/ipp-usb` (dibangun dari sumber `OpenPrinting/ipp-usb`, hasil build ARM64 native).
- Unit: `ipp-usb.socket` (enabled) dan `ipp-usb.service` (static, dipicu socket dan udev).
- Rule udev: `/lib/udev/rules.d/71-ipp-usb.rules`. Printer dengan antarmuka USB kelas 7/1/4 otomatis memicu `ipp-usb`, termasuk saat kabel dicabut lalu dipasang lagi.
- Konfigurasi: `/etc/ipp-usb/ipp-usb.conf` (`interface = loopback`, port mulai `60000`).
- Sebelumnya dipakai `ippusbxd` 1.34. Paket itu sudah dihapus karena membalas permintaan eSCL dengan isi yang tertukar (`ScannerCapabilities` dijawab dengan data `ScannerStatus`) sehingga scan gagal.
- Cek status: `ipp-usb status`.

### 3.2 sane-airscan
- Dibangun dari sumber `alexpevzner/sane-airscan` untuk Ubuntu 20.04 `arm64`, dipasang ke `/usr/lib/aarch64-linux-gnu/sane/libsane-airscan.so.1`.
- Konfigurasi: `/etc/sane.d/airscan.conf` (bawaan, penemuan otomatis; cadangan di `airscan.conf.bak`) dan `/etc/sane.d/dll.d/airscan`.
- Nama perangkat: `airscan:e0:Brother DCP-T220 (USB)` (lihat dengan `scanimage -L`).
- Di `/etc/sane.d/dll.conf`, baris `escl` dinonaktifkan (`#escl`). Alasannya, backend `escl` bawaan SANE 1.0.29 crash (`double free`) saat membaca blok `[device]` dan juga membuat perangkat dobel. Baris `brother_dcpt220` juga dinonaktifkan. Cadangan: `dll.conf.bak`.
- Paket `.deb` `sane-airscan` versi Debian pernah gagal dipasang (butuh `libjpeg62-turbo` dan `libgnutls30 >= 3.7.0`) dan sudah di-purge. Jangan memasang `.deb` Debian di mesin ini.

### 3.3 CUPS
- Antrean: `DCPT220`, driver `Brother DCPT220 CUPS`, URI perangkat `ipp://localhost:60000/ipp/print`, dibagikan (`Shared Yes`), jadi printer default. Antrean lama `DCP_T220` (driver IPP Everywhere) sudah dihapus.
- `/etc/cups/cupsd.conf`: `LogLevel warn`, `MaxLogSize 2m`, `Port 631`, `ServerAlias *`, `Browsing On`, `BrowseLocalProtocols dnssd`. Cadangan: `cupsd.conf.bak`.
- TLS: sertifikat self-signed SHA-256, RSA 2048, berlaku sampai 2036, di `/etc/cups/ssl/armbian.crt` dan `armbian.key`, dengan SAN `armbian`, `armbian.local`, `10.0.0.27`, `100.98.108.40`, `127.0.0.1`. Ada symlink SNI untuk `armbian.local`, `10.0.0.27` dan `100.98.108.40`. Cadangan folder lama: `/etc/cups/ssl.bak`.
- Penemuan perangkat: Avahi mengiklankan `DCPT220 @ armbian` sebagai `_ipp._tcp`, `_ipps._tcp` dan `_universal._sub._ipp._tcp` (AirPrint).

### 3.4 Web scanner (`scanserver`)
- Kode: `/opt/scanserver/app.py` (Python 3.8, Pillow 7.0.0, tanpa paket tambahan) dan `/opt/scanserver/static/index.html` (tanpa CDN, bisa dipakai offline di LAN).
- Cadangan UI sebelum fitur preview: `/opt/scanserver/static/index.html.bak`.
- Service: `scanserver.service` (enabled), mendengarkan `0.0.0.0:8080`.
- Data sementara: `/tmp/scanserver_data` (tmpfs, hilang saat reboot). Sesi dihapus otomatis setelah 6 jam atau bila lebih dari 20 sesi; maksimal 50 halaman per sesi.

## 4. Cara pakai

### 4.1 Mencetak dari perangkat
- **iPhone/iPad:** pilih `DCPT220 @ armbian` di dialog cetak (AirPrint), perangkat harus satu jaringan Wi-Fi.
- **Android:** gunakan Default Print Service atau Mopria, pilih `DCPT220 @ armbian`.
- **Manual (termasuk lewat Tailscale, karena mDNS tidak lewat Tailscale):**
  - `ipp://10.0.0.27:631/printers/DCPT220`
  - `ipps://10.0.0.27:631/printers/DCPT220` (sertifikat self-signed)
  - `ipp://100.98.108.40:631/printers/DCPT220`
- Bila ada entri lama bernama `Brother DCP-T220 @ armbian` di HP, hapus entri itu.

### 4.2 Scan lewat web (`http://10.0.0.27:8080`)
Pengaturan: resolusi `100/200/300/600` DPI, mode `Color`/`Gray`/`BW` (hitam-putih tajam untuk dokumen), kertas `A4`/`Letter`/`A5`/`KTP`/`Full`, brightness dan contrast `-100..100`, nama file, dan format output `PDF`, `TIFF`, `JPEG`, `PNG`, `WebP`, `BMP` (kualitas `50..98` untuk JPEG/WebP).

**Satu halaman:**
1. Tekan **Scan & Preview**. Hasil tampil di panel Preview.
2. Cek hasilnya. Tersedia **Putar** kiri/kanan, **Scan Ulang** dan **Buang**.
3. Tekan **Download** untuk mengunduh. Format dan nama file dibaca saat tombol ini ditekan. Hasil sementara di server dihapus setelah download.

**Banyak halaman:**
1. Tekan **+ Tambah ke Multi-Halaman** untuk tiap lembar. Tiap halaman punya thumbnail (klik untuk preview besar), putar, geser kiri/kanan, hapus, dan **Unduh Halaman Ini**.
2. Tekan **Download Semua Halaman**.
   - `PDF` dan `TIFF`: semua halaman digabung jadi satu file multi-halaman.
   - `JPEG`, `PNG`, `WebP`, `BMP`: bila lebih dari satu halaman, hasilnya satu file `.zip`; satu halaman diunduh langsung.
3. Opsi "Kosongkan daftar halaman otomatis" menghapus sesi setelah Download Semua Halaman.

Hanya satu scan boleh berjalan sekali waktu. Permintaan kedua dijawab `409` (scanner sibuk).

### 4.3 Scan dari terminal
```bash
scanimage -L
scanimage -d 'airscan:e0:Brother DCP-T220 (USB)' --resolution 200 --mode Color --format=png -o scan.png
```
`scanimage` tidak punya `--format=pdf`; gunakan web scanner atau konversi sendiri.

## 5. API web scanner

| Metode dan path | Fungsi |
|---|---|
| `GET /` | Halaman web |
| `GET /api/status[?refresh=1]` | Status scanner: `online`, `device`, `busy`, sisa `/tmp`, daftar format dan DPI |
| `GET /api/session/<sid>/pages` | Daftar halaman dalam sesi |
| `POST /api/session/<sid>/scan` | Scan satu halaman ke sesi. Body JSON: `dpi`, `mode`, `paper`, `brightness`, `contrast` |
| `GET /api/session/<sid>/page/<pid>/thumb` atau `/preview` | Thumbnail atau preview JPEG |
| `POST /api/session/<sid>/page/<pid>/rotate` | Body `{"direction":"cw"\|"ccw"}` |
| `POST /api/session/<sid>/reorder` | Body `{"order":[pid,...]}` |
| `DELETE /api/session/<sid>/page/<pid>` | Hapus satu halaman |
| `DELETE /api/session/<sid>` | Hapus seluruh sesi |
| `GET /api/session/<sid>/export?format=&quality=&filename=[&page=<pid>][&autoclear=1]` | Unduh hasil |
| `POST /api/quick-scan` | Scan satu halaman dan langsung mengembalikan file. Masih ada di server tetapi tidak dipakai UI saat ini |

`<sid>` dan `<pid>` berupa heksadesimal 8 sampai 64 karakter. Kesalahan input dijawab `400`, data tidak ada `404`, scanner sibuk `409`.

## 6. Operasi harian

```bash
# status semua layanan
systemctl is-active cups avahi-daemon ipp-usb scanserver
ipp-usb status
lpstat -p -v -d
scanimage -L

# restart web scanner dan lihat log
systemctl restart scanserver
journalctl -u scanserver -n 50 --no-pager

# cek kesehatan disk
df -h / /var/log /tmp
```

Rollback UI ke versi sebelum preview:
```bash
cp /opt/scanserver/static/index.html.bak /opt/scanserver/static/index.html
```
Berkas statis dibaca ulang tiap request, jadi tidak perlu restart service.

## 7. Troubleshooting

| Gejala | Yang dicek |
|---|---|
| `scanimage -L` kosong | Pastikan printer menyala dan kabel USB tersambung. Jalankan `ipp-usb status`, lalu `curl http://localhost:60000/eSCL/ScannerCapabilities`. Cabut dan pasang kabel USB bila `ipp-usb` tidak mengenali perangkat. |
| Cetak gagal atau antrean berhenti | `lpstat -p -v`. Pastikan `ipp-usb` aktif dan printer menyala. Antrean yang terhenti diaktifkan lagi dengan `cupsenable DCPT220`. |
| Printer tidak muncul di HP | Pastikan satu jaringan Wi-Fi, lalu `avahi-browse -r -t _ipp._tcp` dan `systemctl is-active cups avahi-daemon`. Lewat Tailscale tambahkan manual (bagian 4.1). |
| Web scanner menampilkan Offline | Tekan **Cek Ulang**, atau `systemctl restart scanserver`. Bila tetap offline, periksa `scanimage -L`. |
| Scan 600 DPI gagal | Lihat batas timeout di bagian 8. |
| IPPS ditolak | Sertifikat self-signed, klien harus mengizinkannya. Pastikan `/etc/cups/ssl/armbian.crt` ada dan `systemctl restart cups`. |

## 8. Batasan dan perbaikan terbaru

Perbaikan yang sudah diterapkan di kode `scanserver`:
- **Download multi-halaman & "Unduh Halaman Ini"** kini memakai `fetch` (tidak lagi `window.location.href`), sehingga bila terjadi error pesan tampil di alert tanpa menutup UI dan daftar halaman tidak ikut terhapus sebelum unduhan berhasil.
- **Timeout scan dinaikkan menjadi 180 detik** (sebelumnya 90 detik) agar scan 600 DPI A4 berwarna punya margin aman.
- **Ekspor tidak lagi menahan `META_LOCK`:** file halaman di-snapshot lewat hardlink/salinan sementara lalu `META_LOCK` dilepas selama encoding Pillow, dan `autoclear` hanya menghapus halaman yang diekspor.
- **Deteksi online/offline otomatis:** `discover_device()` mengecek socket loopback `ipp-usb` (`127.0.0.1:60000`) dan TTL cache 15 detik, ditambah polling UI tiap 15 detik saat tab aktif, sehingga status langsung berubah `Offline` saat printer mati tanpa perlu klik Cek Ulang.
- **Hemat RAM & ukuran file:** mode `BW` disimpan sebagai PNG 1-bit (`mode="1"`), ekspor PDF memakai mode `"L"` untuk grayscale/BW (menghindari konversi paksa ke RGB sekaligus menghindari bug PDF mode `"1"` tak terkompresi di Pillow 7.0.0), halaman campuran DPI dinormalisasi ke DPI halaman pertama, dan koneksi HTTP memakai `Connection: close` + socket timeout 30 detik.
- **Pembersihan sesi yatim berkala:** `prune_old_sessions()` dipicu periodik (tiap 10 menit di `/api/status` dan di `/api/quick-scan`).

Batasan yang masih berlaku:
1. **Memori saat puluhan halaman 600 DPI:** Pillow tetap memuat halaman yang digabung ke PDF/TIFF ke memori sekaligus; pada perangkat dengan RAM ~1,1 GB, untuk puluhan halaman berwarna 600 DPI sebaiknya tetap gunakan 200–300 DPI.
2. **Tanpa autentikasi** di port 8080 (berjalan sebagai `root`). Jalankan hanya di jaringan tepercaya (LAN atau Tailscale).
3. **Printer harus dinyalakan manual.** USB tidak bisa menyalakan printer yang mati. Auto Power Off diatur di sisi printer, bukan dari Armbian. Menyalakan otomatis lewat smart plug hanya mungkin jika printer menyala sendiri saat listrik masuk (belum dicek).

## 9. Status verifikasi

**Sudah diuji di server ini:**
- Scan lewat `sane-airscan` dan `ipp-usb`: PNG 100 DPI beberapa kali, serta 300 DPI Gray Letter, 200 DPI BW KTP dan 600 DPI Color A4 lewat web.
- Ekspor `PDF` (2 halaman terverifikasi 2 halaman), `TIFF` (2 frame), serta `JPEG`/`PNG`/`WebP`/`BMP` (ZIP isi 2 file), plus ekspor satu halaman dan `autoclear`.
- Preview, putar, ubah urutan, hapus, dan alur Scan & Preview lewat API; JavaScript UI lolos `node --check`.
- Kunci scanner: dua scan bersamaan menghasilkan `200` dan `409`. Input salah dijawab `400`/`404`.
- Cetak: `Get-Printer-Attributes` dan `Validate-Job` (`image/urf`, `application/pdf`, `image/pwg-raster`, `image/jpeg`) lewat HTTP dan HTTPS dari PC di LAN, termasuk header `Host` untuk IP Tailscale. Kertas test print sempat keluar dari printer saat antrean masih bernama `DCPT220`/`DCP_T220` (dikonfirmasi pemilik).
- Iklan Avahi untuk `DCPT220 @ armbian` pada `_ipp._tcp`, `_ipps._tcp` dan `_universal._sub._ipp._tcp`.
- Semua service di bagian 6 aktif dan di-enable untuk boot; file penting berada di penyimpanan permanen.

**Belum diverifikasi:**
- Cetak sungguhan dari iPhone dan Android.
- Tampilan dan klik tombol web scanner di Safari iPhone atau Chrome Android (hanya sintaks skrip dan API yang diuji).
- Reboot sungguhan. Yang dicek hanya status enabled dan file persisten.
- Perilaku CUPS saat job masuk ketika printer mati.
- Penyalaan otomatis printer (lihat bagian 8 nomor 7).
