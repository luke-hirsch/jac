import { Checkbox } from "@/components/ui/checkbox";
import { Label } from "@/components/ui/label";
import {
  COACH_SCOPES,
  SCOPE_LABELS,
  toggleScope,
  type CoachScope,
} from "@/lib/coach";

/** What a coach link (or the owner's own Excel file) shows: one box per pick. `hints` adds the
 *  line that says what each one means. */
export function ScopePicker({
  id,
  value,
  onChange,
  disabled = false,
  hints = false,
}: {
  id: string;
  value: readonly CoachScope[];
  onChange: (scopes: CoachScope[]) => void;
  disabled?: boolean;
  hints?: boolean;
}) {
  return (
    <div className="grid gap-x-6 gap-y-3 sm:grid-cols-2">
      {COACH_SCOPES.map((scope) => (
        <div key={scope} className="flex items-start gap-2">
          <Checkbox
            id={`${id}-${scope}`}
            checked={value.includes(scope)}
            disabled={disabled}
            onCheckedChange={(v) =>
              onChange(toggleScope(value, scope, v === true))
            }
          />
          <div className="space-y-0.5">
            <Label htmlFor={`${id}-${scope}`}>
              {SCOPE_LABELS[scope].label}
            </Label>
            {hints && (
              <p className="text-xs text-muted-foreground">
                {SCOPE_LABELS[scope].hint}
              </p>
            )}
          </div>
        </div>
      ))}
    </div>
  );
}
