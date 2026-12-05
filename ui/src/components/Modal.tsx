import { useEffect, useRef, type ReactNode } from 'react'

// Minimal accessible modal: Escape to close, focus moves into the dialog, click
// on the backdrop closes. Used by New Task and the in-app confirm dialog.
export function Modal({
  title,
  onClose,
  children,
  labelledBy = 'tb-modal-title',
}: {
  title: string
  onClose: () => void
  children: ReactNode
  labelledBy?: string
}): ReactNode {
  const ref = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    document.addEventListener('keydown', onKey)
    ref.current?.focus()
    return () => document.removeEventListener('keydown', onKey)
  }, [onClose])

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-slate-900/40 p-4 sm:items-center"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div
        ref={ref}
        role="dialog"
        aria-modal="true"
        aria-labelledby={labelledBy}
        tabIndex={-1}
        className="tb-card w-full max-w-lg p-5 outline-none"
      >
        <div className="mb-4 flex items-center justify-between">
          <h2 id={labelledBy} className="text-base font-semibold text-slate-900">
            {title}
          </h2>
          <button
            type="button"
            className="rounded p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-600"
            onClick={onClose}
            aria-label="Close dialog"
          >
            ✕
          </button>
        </div>
        {children}
      </div>
    </div>
  )
}
