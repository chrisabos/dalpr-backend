// The shared sign-in page: one form for every portal. After sign-in it opens the only portal the
// account is linked to, or lists them so the person can choose (see Portal.route in common.js).
"use strict";

window.Portal.boot({
  portal: null,
  signinNote: "One sign-in for the agency portal, the driver portal and the operator console.",
  onSignedIn: () => {},
});
