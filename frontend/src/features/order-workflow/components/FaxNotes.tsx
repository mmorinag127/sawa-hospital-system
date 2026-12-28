import { useState, type ReactNode } from "react";
import { Popover } from "@mui/material";
import type { OcrResult } from "../../orders/workflowTypes";

type Note = NonNullable<OcrResult["fax_notes"]>[number];

export function FaxNotes({ notes, compact, children }: {
  notes?: Note[]; compact?: boolean; children: ReactNode;
}) {
  const [open, setOpen] = useState<{ anchor: HTMLElement; note: Note }>();
  if (!notes?.length) return <>{children}</>;
  return <div style={{ position: "relative", margin: "0 auto",
    width: compact ? "min(100%, 78vh * 2401 / 2321)" : "100%", minWidth: compact ? 0 : 920 }}>
    {children}
    {notes.map(note => {
      const [x, y, right, bottom] = note.box;
      return <button type="button" key={note.cell}
        aria-label={note.label + "の備考を表示"} aria-haspopup="dialog"
        onClick={event => setOpen({ anchor: event.currentTarget, note })}
        style={{ position: "absolute", zIndex: 4, cursor: "pointer", background: "transparent",
          padding: 0, border: 0, left: x+"%", top: y+"%", width: (right-x)+"%", height: (bottom-y)+"%" }} />;
    })}
    <Popover open={!!open} anchorEl={open?.anchor} onClose={() => setOpen(undefined)}
      anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
      transformOrigin={{ vertical: "top", horizontal: "right" }}>
      <div role="dialog" aria-label="FAXの備考" style={{ padding: 16, maxWidth: 360, overflowWrap: "anywhere" }}>
        <strong>{open?.note.label}</strong>
        <p style={{ whiteSpace: "pre-wrap" }}>{open?.note.text}</p>
        <button type="button" onClick={() => setOpen(undefined)}>閉じる</button>
      </div>
    </Popover>
  </div>;
}
