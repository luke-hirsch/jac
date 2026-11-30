import { useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import {
  MAX_FITS_WHEN_LEN,
  MAX_SHOWS_LEN,
  MAX_STORY_LEN,
  USE_OPTIONS,
  emptyAnecdote,
  useSaveAnecdote,
  validateAnecdote,
  type Anecdote,
  type AnecdoteInput,
  type AnecdoteUse,
} from "@/lib/queries/personality";

/** Create or edit one anecdote. Mounted per open (keyed by the caller), so the form starts from
 *  the anecdote it was opened with. */
export function AnecdoteEditor({
  anecdote,
  open,
  onOpenChange,
}: {
  anecdote: Anecdote | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const [form, setForm] = useState<AnecdoteInput>(() =>
    anecdote
      ? {
          title: anecdote.title,
          story: anecdote.story,
          shows: anecdote.shows,
          use: anecdote.use,
          fits_when: anecdote.fits_when,
        }
      : emptyAnecdote(),
  );
  const [tried, setTried] = useState(false);
  const save = useSaveAnecdote();
  const errors = validateAnecdote(form);
  const set = <K extends keyof AnecdoteInput>(k: K, v: AnecdoteInput[K]) =>
    setForm((f) => ({ ...f, [k]: v }));
  const shown = (k: keyof AnecdoteInput) =>
    tried && errors[k] ? (
      <p className="text-xs text-destructive">{errors[k]}</p>
    ) : null;

  function submit() {
    setTried(true);
    if (Object.keys(errors).length) return;
    save.mutate(
      { id: anecdote?.id, ...form },
      {
        onSuccess: () => {
          toast.success(anecdote ? "Anecdote saved" : "Anecdote added");
          onOpenChange(false);
        },
        onError: () => toast.error("Could not save the anecdote"),
      },
    );
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="grid grid-rows-[auto_minmax(0,1fr)_auto] gap-4 overflow-hidden sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>
            {anecdote ? "Edit anecdote" : "New anecdote"}
          </DialogTitle>
          <DialogDescription>
            A moment or a note on how you work, in your words, and what it says
            about you without its facts.
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-4 overflow-y-auto px-1">
          <div className="grid gap-2">
            <Label htmlFor="a-title">Title</Label>
            <Input
              id="a-title"
              value={form.title}
              placeholder="e.g. West Highland Way"
              onChange={(e) => set("title", e.target.value)}
            />
            {shown("title")}
          </div>
          <div className="grid gap-2">
            <Label htmlFor="a-story">Story</Label>
            <Textarea
              id="a-story"
              rows={5}
              value={form.story}
              placeholder="Where, when, what happened, what you did. Or how you work."
              onChange={(e) => set("story", e.target.value)}
            />
            <p className="text-xs text-muted-foreground">
              {form.story.trim().length}/{MAX_STORY_LEN}. The facts live here
              and nowhere else.
            </p>
            {shown("story")}
          </div>
          <div className="grid gap-2">
            <Label htmlFor="a-shows">What it shows</Label>
            <Textarea
              id="a-shows"
              rows={2}
              value={form.shows}
              placeholder="e.g. Seeks out the hard way, keeps going."
              onChange={(e) => set("shows", e.target.value)}
            />
            <p className="text-xs text-muted-foreground">
              {form.shows.trim().length}/{MAX_SHOWS_LEN}. Values, how you work,
              what drives you: no names, places or dates. Your personality is
              written from these lines.
            </p>
            {shown("shows")}
          </div>
          <div className="grid gap-2">
            <Label>Use</Label>
            <Select
              value={form.use}
              onValueChange={(v) => set("use", v as AnecdoteUse)}
            >
              <SelectTrigger>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {USE_OPTIONS.map((o) => (
                  <SelectItem key={o.value} value={o.value}>
                    {o.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          {form.use === "story" && (
            <div className="grid gap-2">
              <Label htmlFor="a-fits">Fits when</Label>
              <Textarea
                id="a-fits"
                rows={2}
                value={form.fits_when}
                placeholder="e.g. A Scottish employer; outdoor or tourism."
                onChange={(e) => set("fits_when", e.target.value)}
              />
              <p className="text-xs text-muted-foreground">
                {form.fits_when.trim().length}/{MAX_FITS_WHEN_LEN}. The
                employers, sectors or places it opens a letter for.
              </p>
              {shown("fits_when")}
            </div>
          )}
        </div>

        <DialogFooter>
          <Button variant="ghost" onClick={() => onOpenChange(false)}>
            Cancel
          </Button>
          <Button disabled={save.isPending} onClick={submit}>
            {save.isPending ? "Saving…" : anecdote ? "Save" : "Add"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
