/* External Video Hosting Configuration for Toco Interactive Showcase
 *
 * The 4 demo MP4 files (~72 MB total) are kept outside Git to keep repository clones fast.
 * Set `window.TOCO_VIDEO_BASE_URL` to a public Cloudflare R2 bucket, CDN, or GitHub Releases
 * base URL (trailing slash optional) containing:
 *   - t06_clean.mp4
 *   - t09_clean.mp4
 *   - t10_clean.mp4
 *   - t01_clean.mp4
 *
 * You can also override dynamically via URL query param: ?video_base=https://cdn.example.com/toco
 * Leave empty ("") to load MP4 files from local `showcase/videos/`.
 */
window.TOCO_VIDEO_BASE_URL = "https://toco-showcase.pages.dev/videos";
