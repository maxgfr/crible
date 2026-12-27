import React from "react";
import ReactDOM from "react-dom/client";
import App from "./App";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { sync } from "./sync/switch";
import "./styles.css";

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <ErrorBoundary>
      <App />
    </ErrorBoundary>
  </React.StrictMode>,
);

// nothing of it is loaded unless a storage was set up; a failure is told by
// its panel, and the next change tries again
if (sync.isSetUp()) sync.load().catch(() => {});
