import type { MetadataRoute } from "next";

/**
 * Web app manifest for "Add to Home Screen" / PWA installs.
 *
 * iOS Safari reads the `appleWebApp` metadata in `app/layout.tsx` for the
 * standalone shell (full-screen without the address bar); this manifest is
 * what Chrome/Edge/Android and the iOS 15+ web-app manifest path consume.
 * `start_url` points at the chat workspace, which is what the app opens to.
 */
export default function manifest(): MetadataRoute.Manifest {
  return {
    name: "DeepTutor",
    short_name: "DeepTutor",
    description: "Agent-native intelligent learning companion",
    id: "/",
    start_url: "/chat",
    scope: "/",
    display: "standalone",
    background_color: "#fdfcf9",
    theme_color: "#fdfcf9",
    icons: [
      {
        src: "/brand/icon-192.png",
        sizes: "192x192",
        type: "image/png",
        purpose: "any",
      },
      {
        src: "/brand/icon-512.png",
        sizes: "512x512",
        type: "image/png",
        purpose: "any",
      },
      {
        src: "/brand/icon-maskable-512.png",
        sizes: "512x512",
        type: "image/png",
        purpose: "maskable",
      },
    ],
  };
}
