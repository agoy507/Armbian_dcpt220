# Armbian_dcpt220

Print server dan web scanner untuk Brother DCP-T220 (USB) di Armbian / Ubuntu 20.04 `arm64`.

- Cetak dari iPhone (AirPrint), Android (Mopria), Windows, macOS dan Linux lewat CUPS (`DCPT220`).
- Scan lewat web (`http://<ip-server>:8080`): preview, banyak halaman, ekspor `PDF`, `TIFF`, `JPEG`, `PNG`, `WebP`, `BMP`.
- Stack: `ipp-usb` + CUPS + Avahi + `sane-airscan` + server Python kecil (`scanserver`).

Dokumentasi lengkap (arsitektur, cara pakai, API, troubleshooting, bug yang diketahui, status verifikasi):
[docs/armbian-brother-dcp-t220.md](docs/armbian-brother-dcp-t220.md)

## Isi repo

| Path di repo | Lokasi di server | Keterangan |
|---|---|---|
| `scanserver/app.py` | `/opt/scanserver/app.py` | Backend web scanner (Python 3.8, Pillow 7.0.0) |
| `scanserver/static/index.html` | `/opt/scanserver/static/index.html` | Antarmuka web (tanpa CDN) |
| `systemd/scanserver.service` | `/etc/systemd/system/scanserver.service` | Unit systemd, port `8080` |
| `config/cupsd.conf` | `/etc/cups/cupsd.conf` | Snapshot konfigurasi CUPS yang dipakai |
| `docs/` | - | Dokumentasi |

Berkas di repo adalah salinan dari yang terpasang di server saat repo ini dibuat.

## Memasang web scanner

Prasyarat: `scanimage -L` sudah menampilkan scanner (lihat dokumentasi bagian 3.1 dan 3.2 untuk `ipp-usb` dan `sane-airscan`), Python 3.8 dan Pillow.

```bash
mkdir -p /opt/scanserver/static
cp scanserver/app.py /opt/scanserver/app.py
cp scanserver/static/index.html /opt/scanserver/static/index.html
chmod 755 /opt/scanserver/app.py
cp systemd/scanserver.service /etc/systemd/system/scanserver.service
systemctl daemon-reload
systemctl enable --now scanserver.service
```

Buka `http://<ip-server>:8080`.

## Catatan keamanan

Web scanner tidak memakai login. Jalankan hanya di jaringan tepercaya (LAN atau Tailscale).
Password, kunci privat TLS, dan sertifikat tidak disimpan di repo ini.

## Lisensi

Belum ditentukan.
