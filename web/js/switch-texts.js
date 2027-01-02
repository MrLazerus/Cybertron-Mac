// What the information button next to each switch says: what the switch does, what it installs or changes, and how
// to turn it off. Plain words, for somebody who has never seen Cybertron before. No DOM here.

export const SWITCH_INFO = {
  clearKey: {
    does: 'Deletes the key Cybertron has stored for this provider when you press Save.',
    changes: 'Only the stored key goes. If the provider needs one, programs that use it cannot work until you enter a new one.',
    off: 'Switch it off again before you save, and the key stays.',
  },
  vision: {
    does: 'Tells Cybertron that this model understands pictures, so screenshots of the program\'s screen are sent to it.',
    changes: 'Installs nothing. Pictures use more of the model\'s memory and can cost more.',
    off: 'Switch it off and press Save. Programs then work with text only.',
  },
  verifyTls: {
    does: 'Checks that the connection really goes to the right server, and not to somebody in between.',
    changes: 'Installs nothing. Leave it on unless you run the server yourself and know that its certificate is home-made.',
    off: 'Switch it off and save. Your key could then be read on the way.',
  },
  defaultProvider: {
    does: 'New programs use this provider unless you pick another one.',
    changes: 'Programs you already have keep the provider they use now.',
    off: 'Make another provider the default one.',
  },
  mcpEnabled: {
    does: 'Gives programs the tools of this server.',
    changes: 'Installs nothing. Cybertron connects to the server when a program needs it.',
    off: 'Switch it off and save. The settings stay, so you can switch it on again later.',
  },
  mcpTool: {
    does: 'Offers this one tool to your programs.',
    changes: 'Installs nothing.',
    off: 'Switch it off and save. The other tools of the server stay as they are.',
  },
  internet: {
    does: 'Lets this program open web pages and download files.',
    changes: 'Installs nothing. It changes only what this program can reach, and it takes effect at once.',
    off: 'Switch it off here with one click. The program then reaches nothing outside Cybertron.',
  },
  sudo: {
    does: 'Gives this program full control of the machine the programs run on, so it can install software there.',
    changes: 'Installs nothing by itself. But the program can then read and change everything there, also the files of other programs.',
    off: 'Switch it off here. Restart the program\'s desktop too, so that nothing with full control keeps running.',
  },
  routine: {
    does: 'Runs this routine by itself at the times of its schedule.',
    changes: 'Installs nothing. Each run uses your model provider, as a message from you would.',
    off: 'Switch it off and press Save. The routine stays in the list.',
  },
  brainFile: {
    does: 'Lets programs read this file.',
    changes: 'Installs nothing. The file itself is not changed.',
    off: 'Switch it off here. The file is kept, and programs ignore it.',
  },
  wizardInternet: {
    does: 'Lets the new program open web pages and download files.',
    changes: 'Installs nothing. It changes only what this program can reach.',
    off: 'Switch it off here, or later in the program\'s Resources.',
  },
  wizardReview: {
    does: 'The new program reads its files once when it starts, and tells you how they could be better organised.',
    changes: 'It changes none of your files. Archives you uploaded are unpacked. The review uses your model provider once.',
    off: 'Switch it off here, before you create the program.',
  },
};
