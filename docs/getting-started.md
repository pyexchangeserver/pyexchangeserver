# Your first mailbox, from server to phone

Start with one address you control. A good first test is to accept a meeting on your
iPhone, move it on the organiser's calendar and see the new time on your Mac. That
checks more of the setup than sending yourself a message.

**Already have a mailbox?** Skip to [your sign-in details](#2-get-your-sign-in-details),
[add an iPhone or iPad](#3-add-an-iphone-or-ipad) or [add a Mac](#4-add-a-mac).
If you only want to explore the browser apps, [try the local demo](../README.md#try-it-locally).
It uses plain HTTP on your computer. A device needs a server with trusted HTTPS.

## 1. Give the server a test address

If this is your first mail server, keep your current provider running while you test.
A spare domain works well for a rehearsal. Adding an account here starts a new mailbox.
Your old mail and events stay with the old provider unless you move them.

1. **Check the host.** You need a domain you can edit, a public IP address and a route for
   incoming SMTP on port 25. Check outbound port 25 and reverse DNS with your provider
   too. A relay can handle outbound mail if needed. [Check the network](dns-and-deliverability.md#1-before-you-start).
2. **Install the server.** Choose [rootless Docker](install-docker.md) for a container
   with one data volume or [systemd](install-systemd.md) for a Linux service. With
   rootless Docker, follow the client IP instructions before the first start.
3. **Follow the setup wizard.** Use the host names and certificate options from your
   installation guide. Save your recovery codes off the server. Keep the setup token,
   backup key and account credentials private.
4. **Check the names.** In this guide, `mail.example.org` is the Exchange host and
   `webmail.example.org` is where you sign in with a browser. Use the names you chose.
   Check the certificate and the `autodiscover` entry for your email domain.
   [Publish the DNS records](dns-and-deliverability.md) with MX last. Changing MX directs
   incoming mail to the new server.
5. **Try webmail first.** Sign in at your webmail address. The first user is the admin.
   To test an invitation between two people on this server, add another address under
   **Account → Admin → Users**. Use a separate browser profile for the other person.

## 2. Get your sign-in details

Your username is your **full email address**, such as `alex@example.org`. The password
depends on how you sign in.

| Where | With two-step sign-in | Without two-step sign-in |
|---|---|---|
| Webmail | Usual password, then your code | Usual password |
| Exchange on iPhone, iPad or Mac | A separate app password for each device | Usual password |
| An SMTP client | Its own app password | Usual password |

For an app password, open **Settings → Sign-in and security → App passwords** in webmail.
On version 0.1.5, go directly to **Settings → App passwords**.
Give it a recognisable name such as *Kitchen iPad*. Confirm with your webmail password
and code. Copy the generated password when you see it. You can only see it once.

An app password gives access to your account. If a device goes missing,
[revoke its password](operations.md#app-passwords). Changing your main password revokes
all app passwords. Devices will need new ones.

## 3. Add an iPhone or iPad

1. Open **Settings → Apps → Mail → Mail Accounts → Add Account**. On older versions look
   under **Settings → Mail → Accounts**.
2. Choose **Microsoft Exchange**. Enter your email address and a description you'll
   recognise in all five apps.
3. If offered a choice, use **Configure Manually**. Enter the password from step 2.
   If asked for a server, enter your Exchange host, for example `mail.example.org`.
   Leave **Domain** blank and use your full email address as **Username**.
4. Enable **Mail**, **Contacts**, **Calendars**, **Reminders** and **Notes**, then save.
   Open Calendar and look for the new account under **Calendars**.

## 4. Add a Mac

1. Open **System Settings → Internet Accounts → Add Account → Microsoft Exchange**.
2. Enter your name and email address. Choose **Configure Manually** if prompted and use
   the password you prepared for the Mac. Autodiscover normally supplies the server details.
3. If the Mac asks for internal and external URLs, use your HTTPS EWS address for both,
   for example `https://mail.example.org/EWS/Exchange.asmx`. Use your full email address
   as the username.
4. Enable the five apps you want to sync. In Mail, open the Inbox under the new account.

Menu names vary by OS release. If a device sends you to a Microsoft 365 sign-in page,
return to the account setup and look for the manual option. Check
[client support and authentication](protocol-coverage.md) before troubleshooting a
different Exchange client.

## 5. Check the things you use every day

| Try this | Look for |
|---|---|
| Send a message between the two local accounts, then reply on your phone. | The reply reaches the other Inbox and appears in Sent on the Mac. |
| Invite yourself from the second account. Accept on the phone. Have the organiser move the event. | The organiser sees your response. The event on the Mac moves to the new time, with no duplicate. |
| Add a contact in webmail and edit it on the Mac. | The phone shows the edited contact. |
| Make a reminder on the phone and complete it on the Mac. | Both devices agree it's complete. Check the completed items view. |
| Write a line in Notes, then edit it in webmail. | The change appears on the other device in the same folder. |

**Check which account owns the item.** It's easy to create a note in iCloud or a reminder
in a local list while testing Exchange. Choose a folder, list or calendar under the
description you gave this account.

## Where do I change that?

Open **Settings** in the top bar of webmail. The gear opens it on a narrow screen.
On version 0.1.5, use the account menu for Settings and Calendar for date and time.

![Webmail Settings with account controls on the left and links to each app on the right](images/settings.png)

| Scope | Where to go |
|---|---|
| Your account across web apps | **Date and time** for the time zone, clock and start of the week. **Sign-in and security** for passwords and two-step sign-in. **Signed-in browsers** to end a session. |
| One app | **App settings → Mail** for reading, signatures, auto-replies or [rules](rules-editor.md). Choose **Calendar** for event defaults or **Contacts** for name order. |
| A list or folder | Open **Reminders** or **Notes** and choose the list or folder there. |
| An entire server | Admins can open **Admin** from the account menu. It has separate controls for users, domains, delivery and backups. |

Calendar also links to shared date and time preferences. The Apple apps use your device's
own time zone and clock settings. To trust mail forwarded **into** your Inbox, see
**Forwarded mail** under App settings. To forward mail **out**, use a Mail rule.

## If something is missing

- **Webmail works but the device keeps asking for a password.** Check whether you enabled
  two-step sign-in or changed your main password. Try a fresh app password for that device.
- **The account won't verify.** Check that the mail and Autodiscover host names resolve
  from outside your network, the certificate covers them and port 443 is reachable.
  Stop at a certificate warning and fix the name or trust chain.
- **One app stays empty.** Check the app's switch in the Exchange account settings and
  the selected account inside the app. For older mail, check the phone's mail sync period.
- **Local messages work, outside mail fails.** Follow the [delivery checks](dns-and-deliverability.md)
  and [queue troubleshooting steps](operations.md#13-troubleshooting).

## Before anyone depends on it

Make an [encrypted backup](operations.md#4-backups), store the key separately and
[restore a copy](operations.md#52-check-that-a-restore-works). Test mail in both directions
with an outside address as you [move MX](dns-and-deliverability.md#3-publish-mx-last).
For a small business, have a colleague try their usual meeting and mail workflows first.
Decide who can recover an account or restore the server if you're away.
