# Bilet Agent

Masaustu uygulama ile Bubilet uzerinde arama yapar, takip kurar, bulunca en ucuz kategoriyi secip odeme ekranina kadar getirir.

## Ne yapar

- Bubilet'te sanatci/grup sayfasini bulur.
- En yakin etkinligi ve bilet durumunu okur.
- En ucuz kategori linkini bulur.
- Koltuk/ileri adimini denediginde odeme ekranina kadar getirir.
- Uygulama acik kaldigi surece takip listesi icin otomatik kontrol yapar.

## Calistirma

```powershell
python main.py
```

## Arayuz

- `Manual Search`: Tek seferlik arama.
- `Prepare Cart`: Secili isim icin en ucuz kategoriyi hazirlar.
- `Watch List`: Kisisel takip listesi.
- `Auto prepare cart when found`: Bulunca otomatik checkout dene.

## API anahtari

- Ortam degiskeni: `GEMINI_API_KEY`
- Alternatif dosya: `gemini_api_key.txt`

Gemini sadece isim/niyet ayiklama icin yedek olarak kullanilir. Ana kaynak Bubilet'tir.
