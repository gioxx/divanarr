/** @type {import('tailwindcss').Config} */
module.exports = {
  content: [
    "./divanarr/web/templates/**/*.html",
    "./divanarr/web/static/js/*.js",
  ],
  theme: {
    extend: {
      // Semantic colors only: every value comes from static/css/tokens.css.
      colors: {
        bg: "var(--bg)",
        surface: "var(--surface)",
        "surface-2": "var(--surface-2)",
        text: "var(--text)",
        muted: "var(--text-muted)",
        border: "var(--border)",
        accent: "var(--accent)",
        logo: "var(--logo)",
        "accent-text": "var(--accent-text)",
        danger: "var(--danger)",
        ok: "var(--ok)",
        warn: "var(--warn)",
        rate: "var(--rate)",
        "danger-text": "var(--danger-text)",
        "badge-jellyfin": "var(--badge-jellyfin)",
        "badge-plex": "var(--badge-plex)",
        "badge-tracearr": "var(--badge-tracearr)",
      },
      fontFamily: {
        sans: [
          "Geist",
          "system-ui",
          "-apple-system",
          "\"Segoe UI\"",
          "Roboto",
          "\"Helvetica Neue\"",
          "Arial",
          "sans-serif",
        ],
        mono: ["Geist Mono", "ui-monospace", "SFMono-Regular", "Menlo", "monospace"],
      },
    },
  },
  plugins: [],
};
