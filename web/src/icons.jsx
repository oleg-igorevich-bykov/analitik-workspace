import React from "react";

const paths = {
  "alert": "M11 3.5a1.15 1.15 0 0 1 2 0L22 19a1 1 0 0 1-.87 1.5H2.87A1 1 0 0 1 2 19zM12 9v4m0 3.5v.1",
  "arrow-right": "M4 12h15m-6-6 6 6-6 6",
  "branch": "M6 9v6a3 3 0 0 0 3 3h6m-9-3V9m0 6a6 6 0 0 1 6-6h3m-9 0a2 2 0 1 0 0-4 2 2 0 0 0 0 4Zm11 2a2 2 0 1 0 0-4 2 2 0 0 0 0 4Zm0 9a2 2 0 1 0 0-4 2 2 0 0 0 0 4Z",
  "browser": "M3 5h18v14H3zM3 9h18M6 7h.01m3 0h.01",
  "chat": "M20 4H4a1 1 0 0 0-1 1v11a1 1 0 0 0 1 1h3v4l5-4h8a1 1 0 0 0 1-1V5a1 1 0 0 0-1-1ZM7 9h10m-10 4h7",
  "check": "m4 12 5 5L20 6",
  "chevron-down": "m6 9 6 6 6-6",
  "chip": "M6 6h12v12H6zM10 10h4v4h-4zM9 3v3m6-3v3M9 18v3m6-3v3M3 9h3m-3 6h3m12-6h3m-3 6h3",
  "clock": "M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20Zm0-15v5l3 2",
  "copy": "M8 8h12v13H8zM16 8V3H3v13h5",
  "database": "M4 7a8 4 0 1 0 16 0A8 4 0 1 0 4 7Zm0 0v10a8 4 0 0 0 16 0V7M4 12a8 4 0 0 0 16 0",
  "download": "M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5",
  "edit": "M4 20l4-.8L20 7l-3-3L5 16zM14 7l3 3",
  "external": "M13 5h6v6m0-6-8 8m6-1v7H5V7h7",
  "file": "M6 3h8l4 4v14H6zM14 3v5h4M9 12h6m-6 4h6",
  "gauge": "M4 18a8 8 0 1 1 16 0H4Zm8 0 4-7",
  "info": "M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20ZM12 11v6m0-10h.01",
  "key": "M11 13a5 5 0 1 0-4 2l-3 3v3h3l2-2v-2h2l3-3M8 8h.01",
  "layers": "m12 3 9 5-9 5-9-5 9-5ZM3 12l9 5 9-5M3 16l9 5 9-5",
  "link": "M10 13l4-4m-6 6-1 1a3 3 0 1 1-4-4l4-4a3 3 0 0 1 4.2 0m1.8 2 1-1m-1 6a3 3 0 0 0 4 0l4-4a3 3 0 0 0-4-4l-1 1",
  "lock": "M6 10h12v11H6zM8 10V7a4 4 0 0 1 8 0v3m-4 4v3",
  "login": "M12 4h8v16h-8m-8-8h11m-4-4 4 4-4 4",
  "logout": "M12 4H4v16h8m-3-8h11m-4-4 4 4-4 4",
  "paperclip": "M9 14l7-7a2 2 0 0 1 3 3l-9 9a4 4 0 0 1-6-6l9-9",
  "plus": "M12 4v16M4 12h16",
  "power": "M12 2v9m5-6a9 9 0 1 1-10 0",
  "refresh": "M20 4v5h-5m5 0a8 8 0 0 0-14-3M4 20v-5h5m-5 0a8 8 0 0 0 14 3",
  "save": "M4 4h13l3 3v13H4zM8 4v6h8V4M8 20v-6h8v6",
  "send": "m3 4 18 8-18 8 4-8-4-8Zm4 8h14",
  "settings": "M4 6h16M4 12h16M4 18h16M8 3v6m8 0v6m-6 0v6",
  "stop": "M6 6h12v12H6z",
  "swap": "M4 8h16m-5-5 5 5-5 5m5 3H4m5-5-5 5 5 5",
  "table": "M3 5h18v14H3zM3 10h18M3 14.5h18M9 10v9m6-9v9",
  "user": "M16 8a4 4 0 1 1-8 0 4 4 0 0 1 8 0ZM4 21v-1a8 8 0 0 1 16 0v1",
  "x": "m6 6 12 12M6 18 18 6",
};

export function Icon({name, className = ""}) {
  return <svg className={`ui-icon ${className}`} viewBox="0 0 24 24" fill="none"
    stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"
    aria-hidden="true" focusable="false"><path d={paths[name]} /></svg>;
}

export function IconField({name, children}) {
  return <span className="icon-field"><Icon name={name} />{children}</span>;
}
