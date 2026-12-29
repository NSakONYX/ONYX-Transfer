import { isTauri } from "@tauri-apps/api/core";
import { useEffect, useRef } from "react";
import type { Page } from "../components/layout/Sidebar";
import { backendApi } from "../services/backend";

/** Shows the page that ONYX Hub has asked for. The host only passes pages that exist. */
export function useRequestedView(onView: (page: Page) => void) {
  const handler = useRef(onView);
  useEffect(() => { handler.current = onView; });

  useEffect(() => {
    if (!isTauri()) return;
    function take() {
      void backendApi.takeView().then((page) => {
        if (page) handler.current(page as Page);
      }, () => undefined);
    }
    const listening = backendApi.onViewRequested(take);
    // The app may have been started for a page, before anything could listen.
    void listening.then(take, take);
    return () => void listening.then((stop) => stop(), () => undefined);
  }, []);
}
