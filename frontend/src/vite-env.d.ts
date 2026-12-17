/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_JARVIS_TOKEN?: string;
  readonly VITE_JARVIS_BRIDGE?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
