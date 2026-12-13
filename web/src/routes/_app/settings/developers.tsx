import { createFileRoute } from "@tanstack/react-router";
import { DeveloperSettings } from "~/features/developers/components/DeveloperSettings";

type Search = { name?: string };

export const Route = createFileRoute("/_app/settings/developers")({
  // ?name=Quill fills in the new key's name, for an app that sends you here to make its key.
  validateSearch: (s: Record<string, unknown>): Search => ({
    name: typeof s.name === "string" && s.name.trim() ? s.name.trim().slice(0, 40) : undefined,
  }),
  head: () => ({ meta: [{ title: "Developers · Settings · WattsMyPower" }] }),
  component: DeveloperSettings,
});
