import { afterEach, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import AuthLoginModal from '../components/AuthLoginModal'

afterEach(cleanup)

function openForm(onRegister = vi.fn().mockResolvedValue({})) {
  const props = { onClose: vi.fn(), onLogin: vi.fn(), onRegister }
  render(<AuthLoginModal {...props} />)
  fireEvent.click(screen.getByRole('button', { name: 'Create an account' }))
  return props
}
function submit(username, password, repeat) {
  fireEvent.change(screen.getByLabelText('Username'), { target: { value: username } })
  fireEvent.change(screen.getByLabelText('Password'), { target: { value: password } })
  fireEvent.change(screen.getByLabelText('Repeat password'), { target: { value: repeat } })
  fireEvent.click(screen.getByRole('button', { name: 'Create account' }))
}

it('creates the account and closes', async () => {
  const { onClose, onLogin, onRegister } = openForm()
  submit(' visitor ', 'long enough', 'long enough')
  await waitFor(() => expect(onClose).toHaveBeenCalled())
  expect(onRegister).toHaveBeenCalledWith('visitor', 'long enough')
  expect(onLogin).not.toHaveBeenCalled()
})

it.each([
  ['short', 'short', /at least 8 characters/],
  ['long enough', 'long enougH', /do not match/],
])('sends nothing when the password %s is repeated as %s', (password, repeat, message) => {
  const { onRegister } = openForm()
  submit('visitor', password, repeat)
  expect(screen.getByRole('alert').textContent).toMatch(message)
  expect(onRegister).not.toHaveBeenCalled()
})

it.each([
  [{ response: { status: 400, data: { detail: "Username 'visitor' is already taken." } } }, /already taken/],
  [{ response: { status: 403, data: { detail: 'AUTH_ALLOW_REGISTRATION=false' } } }, /does not accept new accounts/],
  [{ response: { status: 422, data: { detail: [{ msg: 'too long' }] } } }, /could not be created/],
  [new Error('Network Error'), /did not answer/],
])('says why the server refused', async (error, message) => {
  const { onClose } = openForm(vi.fn().mockRejectedValue(error))
  submit('visitor', 'long enough', 'long enough')
  expect((await screen.findByRole('alert')).textContent).toMatch(message)
  expect(onClose).not.toHaveBeenCalled()
})

it.each(['Username', 'Password', 'Repeat password'])('keeps the cursor in %s while typing', (label) => {
  openForm()
  const field = screen.getByLabelText(label)
  field.focus()
  fireEvent.change(field, { target: { value: 'a' } })
  expect(document.activeElement).toBe(field)
})
