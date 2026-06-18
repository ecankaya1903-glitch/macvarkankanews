# macvarkanka Railway Render Worker V4 - 30s News + TTS Loop

Bu sürüm V3 news-card worker'ın üstüne iki kritik özellik ekler:

- `target_duration_seconds`: 5-10 saniyelik Kling arka planını 30 saniyeye loop/uzatma
- TTS audio fit: OpenAI TTS kısa gelirse sesi sessizlikle 30 saniyeye pad eder; video erken kesilmez

## Payload yeni alanları

```json
{
  "target_duration_seconds": 30,
  "loop_video_to_target": true,
  "voiceover_text": "30 saniyelik Türkçe seslendirme metni",
  "tts": {"provider":"openai", "model":"tts-1", "voice":"alloy", "api_key":"..."}
}
```

Deploy sonrası n8n tarafında render URL şu olabilir:

`https://macvarkankanews-production.up.railway.app/render`

TTS çalışmazsa response içinde `tts_error` döner; workflow bunu Telegram mesajına ekler.
