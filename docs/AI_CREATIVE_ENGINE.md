# CRMHAY AI Creative Engine (0 USD API)

## Design

- Text generation remains local through Ollama.
- Image/video generation is submitted to a ComfyUI instance on the same machine.
- CRMHAY does not call paid image/video providers or require API keys.
- Generated files are imported only after an administrator explicitly selects **Nhập vào thư viện media**.
- Import writes to `AI_GENERATED/` under the first configured marketing media root. On Windows, the default root is `E:\\HAY DÙNG`.
- Importing a file does not approve or publish a social post. The existing human review workflow remains mandatory.

## Windows setup

1. Install a compatible Python/Git runtime and ComfyUI using the official ComfyUI Windows installation instructions.
2. Start ComfyUI locally and confirm that `http://127.0.0.1:8188/system_stats` returns JSON in the same Windows session/host where CRMHAY runs.
3. In ComfyUI, build a workflow and use **Save (API Format)**. Do not paste the normal UI workflow JSON; CRMHAY expects the API format.
4. In the positive text encoder input, replace the fixed prompt with the literal placeholder `{{PROMPT}}`. If the workflow uses a seed input that accepts text, the optional literal `{{SEED}}` is replaced with a random numeric seed.
5. Open CRMHAY → AI Marketing → AI Creative Engine. Check the local connection, select image/video, paste the workflow JSON and enter a prompt.
6. Submit the task. Copy the returned ComfyUI prompt ID from the success notification, enter it in **Kết quả tác vụ**, and select **Kiểm tra kết quả**.
7. Select an output and click **Nhập vào thư viện media**. The file is copied to `E:\\HAY DÙNG\\AI_GENERATED` when using the default Windows media root, then appears after refreshing the media library.

## Environment variables

Optional:

- `CRM_CREATIVE_COMFYUI_URL=http://127.0.0.1:8188` — loopback only; non-local hosts and remote API URLs are rejected.
- `CRM_MARKETING_MEDIA_ROOTS` — one or more existing media directories separated by the platform path separator. If unset on Windows, CRMHAY uses `E:\\HAY DÙNG`.

The media root must already exist and be accessible by the CRMHAY process. Imported files are saved under its `AI_GENERATED` subfolder.

## Offline FFmpeg video builder\n\nThe AI Marketing media library includes a slideshow builder. Select up to eight indexed images, choose square/landscape/portrait output and scene duration, then build an MP4 with cross-fade transitions. It uses FFmpeg locally (no API and no GPU requirement) and saves the result under `AI_GENERATED/`. Install FFmpeg and ensure `ffmpeg` is available on PATH; optionally set `CRM_FFMPEG_BIN` to its executable path. This first version uses still images only and does not add music, voiceover, captions, or animate source packaging/material.\n\n## Hardware note: 4 GB VRAM / 16 GB RAM

Start with lightweight SD 1.5 image workflows and low resolution/batch size. Do not assume that large video diffusion models will run reliably on 4 GB VRAM. For video, prefer a lightweight frame-generation workflow only after validating it on the actual machine; otherwise use CRMHAY's offline FFmpeg editing pipeline to animate, sequence, transition, and export approved still images. Model downloads may be large but do not incur API charges.

## Safety and limitations

- The workflow JSON is administrator-supplied and is executed by the local ComfyUI installation. Only paste workflows and custom nodes from trusted sources.
- ComfyUI must run on the same host as CRMHAY because the connector intentionally allows loopback only. A cloud CRM deployment cannot reach a ComfyUI service running on a private Windows PC without a separately designed authenticated local agent/tunnel.
- A ComfyUI output is not automatically a CRM post, is not automatically approved, and is never automatically published.
- No API key is required and no paid API call is made by this adapter.
