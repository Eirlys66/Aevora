import React from "react";
import ReactDOM from "react-dom/client";
import App from "./App";
import "./styles.css";
import "./ui/theme.css";
import "./ui/surfaces.css";
import { initializeTheme } from "./ui/theme";

const cleanupTheme = initializeTheme();
if (import.meta.hot) import.meta.hot.dispose(cleanupTheme);

const root = document.getElementById("root");
if (!root) {
  throw new Error("缺少 #root 挂载点");
}

ReactDOM.createRoot(root).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
);
