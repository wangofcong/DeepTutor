import type { LLMSelection } from "@/features/chat/model/protocol";

/**
 * Build the request snapshot for the second half of Deep Research (outline
 * confirmation). It reuses the planning turn's attachments/references, but the
 * model selection and reply language must come from the conversation's
 * current choices — not the historical snapshot, which may still point at a
 * provider the user has since replaced or to the old account language.
 */
export function researchContinuationSnapshot<T extends object>(
  originalSnapshot: T | null | undefined,
  topic: string,
  config: Record<string, unknown>,
  llmSelection: LLMSelection | null | undefined,
  language: string,
):
  | (T & {
      content: string;
      capability: "deep_research";
      config: Record<string, unknown>;
      llmSelection: LLMSelection | null;
      language: string;
    })
  | undefined {
  if (!originalSnapshot) return undefined;
  return {
    ...originalSnapshot,
    content: topic,
    capability: "deep_research",
    config,
    llmSelection: llmSelection ?? null,
    language,
  };
}
