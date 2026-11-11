// Who can be given tool access in IT Tools (assignment grid and the
// credential form's user pickers).
//
// A disabled account (Admin Queue -> Login shows it as "Disabled": not active,
// not an admin) cannot sign in, so it is not offered for new access. Access it
// already holds is not hidden away: disabling an account keeps its tool seats
// (only deleting releases them), so those stay visible to be removed.

export const isDisabledUser = (user) => Boolean(user) && !user.isActive && !user.isAdmin;

// Users a picker lists: every active user, plus any disabled user already
// selected (shown so they can be unticked).
export function pickerUsers(users, selectedIds = []) {
  const selected = new Set((selectedIds || []).map(String));
  return users.filter((user) => !isDisabledUser(user) || selected.has(`${user.id}`));
}

// "Select all": every active user. A disabled user who is already selected
// stays selected, so Select all never quietly removes access.
export function selectAllIds(users, selectedIds = []) {
  const keep = new Set((selectedIds || []).map(String));
  return users
    .filter((user) => !isDisabledUser(user) || keep.has(`${user.id}`))
    .map((user) => `${user.id}`);
}
