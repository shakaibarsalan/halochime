CREATE TABLE "greeting_audio" (
	"version" text PRIMARY KEY NOT NULL,
	"agent_id" text NOT NULL,
	"content_type" text NOT NULL,
	"data" text NOT NULL,
	"created_at" timestamp with time zone DEFAULT now() NOT NULL
);
--> statement-breakpoint
ALTER TABLE "greeting_audio" ADD CONSTRAINT "greeting_audio_agent_id_agents_id_fk" FOREIGN KEY ("agent_id") REFERENCES "public"."agents"("id") ON DELETE cascade ON UPDATE no action;--> statement-breakpoint
CREATE INDEX "greeting_audio_agent_idx" ON "greeting_audio" USING btree ("agent_id");