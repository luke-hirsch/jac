import { Button } from "@/components/ui/button";
import type { CoachLang } from "@/lib/coach";

const LANGS: { value: CoachLang; label: string; name: string }[] = [
  { value: "de", label: "DE", name: "Deutsch" },
  { value: "en", label: "EN", name: "English" },
];

/** German or English, for the coach's page and its Excel file. */
export function LangSwitch({
  value,
  onChange,
  label,
}: {
  value: CoachLang;
  onChange: (lang: CoachLang) => void;
  label: string;
}) {
  return (
    <div role="group" aria-label={label} className="flex gap-1">
      {LANGS.map((l) => (
        <Button
          key={l.value}
          type="button"
          size="sm"
          variant={value === l.value ? "secondary" : "ghost"}
          aria-pressed={value === l.value}
          aria-label={l.name}
          lang={l.value}
          onClick={() => onChange(l.value)}
        >
          {l.label}
        </Button>
      ))}
    </div>
  );
}
