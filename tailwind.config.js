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
        "accent-text": "var(--accent-text)",
        danger: "var(--danger)",
        ok: "var(--ok)",
      },
      fontFamily: {
        sans: [
          "system-ui",
          "-apple-system",
          "\"Segoe UI\"",
          "Roboto",
          "\"Helvetica Neue\"",
          "Arial",
          "sans-serif",
        ],
      },
    },
  },
  plugins: [],
};
