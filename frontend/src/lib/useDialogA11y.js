import { useEffect } from 'react'

const FOCUSABLE_SELECTOR = [
  'a[href]',
  'button:not([disabled])',
  'input:not([disabled])',
  'select:not([disabled])',
  'textarea:not([disabled])',
  '[tabindex]:not([tabindex="-1"])',
].join(', ')

/**
 * Provides Escape-to-close, focus trapping inside the modal/drawer, and focus
 * restoration to the triggering element upon unmount.
 */
export function useDialogA11y(containerRef, onClose) {
  useEffect(() => {
    const previousFocus = document.activeElement
    const container = containerRef.current

    if (container) {
      const firstFocusable = container.querySelector(FOCUSABLE_SELECTOR)
      if (firstFocusable && typeof firstFocusable.focus === 'function') {
        firstFocusable.focus()
      } else if (typeof container.focus === 'function') {
        container.focus()
      }
    }

    function handleKeyDown(e) {
      if (e.key === 'Escape') {
        e.stopPropagation()
        if (typeof onClose === 'function') onClose()
        return
      }
      if (e.key !== 'Tab' || !container) return

      const focusables = Array.from(container.querySelectorAll(FOCUSABLE_SELECTOR))
      if (focusables.length === 0) {
        e.preventDefault()
        return
      }
      const first = focusables[0]
      const last = focusables[focusables.length - 1]
      if (e.shiftKey) {
        if (document.activeElement === first || !container.contains(document.activeElement)) {
          e.preventDefault()
          last.focus()
        }
      } else if (document.activeElement === last || !container.contains(document.activeElement)) {
        e.preventDefault()
        first.focus()
      }
    }

    document.addEventListener('keydown', handleKeyDown)
    return () => {
      document.removeEventListener('keydown', handleKeyDown)
      if (previousFocus && typeof previousFocus.focus === 'function' && document.contains(previousFocus)) {
        previousFocus.focus()
      }
    }
  }, [containerRef, onClose])
}
