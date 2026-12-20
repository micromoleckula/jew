import { webhookCallback, type Bot } from "grammy";
import { createBot } from "@/lib/bot";

export const dynamic = "force-dynamic";

let bot: Bot | null = null;
let handler: ((req: Request) => Promise<Response>) | null = null;

export async function POST(req: Request) {
  if (!bot) {
    bot = createBot();
    handler = webhookCallback(bot, "std/http") as (req: Request) => Promise<Response>;
  }
  return handler!(req);
}
