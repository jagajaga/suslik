// SPDX-License-Identifier: AGPL-3.0-only
// A few keys of `xkbcli compile-keymap --layout us,ru` and the keysymdef.h lines for their symbols, as the OS prints
// them: test input for keyboard.js where the machine running the tests has no XKB data.
export const KEYMAP = `xkb_keymap {
xkb_symbols "pc+us+ru:2" {
	key <TLDE>               {
		symbols[1]= [           grave,      asciitilde ],
		symbols[2]= [     Cyrillic_io,     Cyrillic_IO ]
	};
	key <AE01>               {
		symbols[1]= [               1,          exclam ],
		symbols[2]= [               1,          exclam ]
	};
	key <AD03>               { symbols[1]= [ e, E ], symbols[2]= [ Cyrillic_u, Cyrillic_U ] };
	key <AD05>               { symbols[1]= [ t, T ], symbols[2]= [ Cyrillic_ie, Cyrillic_IE ] };
	key <AD09>               { symbols[1]= [ o, O ], symbols[2]= [ Cyrillic_shcha, Cyrillic_SHCHA ] };
	key <AC03>               { symbols[1]= [ d, D ], symbols[2]= [ Cyrillic_ve, Cyrillic_VE ] };
	key <AC05>               { symbols[1]= [ g, G ], symbols[2]= [ Cyrillic_pe, Cyrillic_PE ] };
	key <AC06>               { symbols[1]= [ h, H ], symbols[2]= [ Cyrillic_er, Cyrillic_ER ] };
	key <AC09>               { symbols[1]= [ l, L ], symbols[2]= [ Cyrillic_de, Cyrillic_DE ] };
	key <AB05>               { symbols[1]= [ b, B ], symbols[2]= [ Cyrillic_i, Cyrillic_I ] };
	key <AB06>               { symbols[1]= [ n, N ], symbols[2]= [ Cyrillic_te, Cyrillic_TE ] };
	key <AB10>               {
		symbols[1]= [           slash,        question ],
		symbols[2]= [          period,           comma ]
	};
	key <LSGT>               { symbols[1]= [ less, greater ], symbols[2]= [ slash, period ] };
};
};
`;

export const KEYSYMS = `
#define XK_exclam                        0x0021  /* U+0021 EXCLAMATION MARK */
#define XK_comma                         0x002c  /* U+002C COMMA */
#define XK_period                        0x002e  /* U+002E FULL STOP */
#define XK_less                         0x003c  /* U+003C LESS-THAN SIGN */
#define XK_greater                      0x003e  /* U+003E GREATER-THAN SIGN */
#define XK_slash                         0x002f  /* U+002F SOLIDUS */
#define XK_1                             0x0031  /* U+0031 DIGIT ONE */
#define XK_question                      0x003f  /* U+003F QUESTION MARK */
#define XK_B                             0x0042  /* U+0042 LATIN CAPITAL LETTER B */
#define XK_grave                         0x0060  /* U+0060 GRAVE ACCENT */
#define XK_b                             0x0062  /* U+0062 LATIN SMALL LETTER B */
#define XK_d                             0x0064  /* U+0064 LATIN SMALL LETTER D */
#define XK_e                             0x0065  /* U+0065 LATIN SMALL LETTER E */
#define XK_g                             0x0067  /* U+0067 LATIN SMALL LETTER G */
#define XK_h                             0x0068  /* U+0068 LATIN SMALL LETTER H */
#define XK_l                             0x006c  /* U+006C LATIN SMALL LETTER L */
#define XK_n                             0x006e  /* U+006E LATIN SMALL LETTER N */
#define XK_o                             0x006f  /* U+006F LATIN SMALL LETTER O */
#define XK_t                             0x0074  /* U+0074 LATIN SMALL LETTER T */
#define XK_asciitilde                    0x007e  /* U+007E TILDE */
#define XK_Cyrillic_io                   0x06a3  /* U+0451 CYRILLIC SMALL LETTER IO */
#define XK_Cyrillic_IO                   0x06b3  /* U+0401 CYRILLIC CAPITAL LETTER IO */
#define XK_Cyrillic_i                    0x06c9  /* U+0438 CYRILLIC SMALL LETTER I */
#define XK_Cyrillic_de                   0x06c4  /* U+0434 CYRILLIC SMALL LETTER DE */
#define XK_Cyrillic_ie                   0x06c5  /* U+0435 CYRILLIC SMALL LETTER IE */
#define XK_Cyrillic_pe                   0x06d0  /* U+043F CYRILLIC SMALL LETTER PE */
#define XK_Cyrillic_er                   0x06d2  /* U+0440 CYRILLIC SMALL LETTER ER */
#define XK_Cyrillic_te                   0x06d4  /* U+0442 CYRILLIC SMALL LETTER TE */
#define XK_Cyrillic_u                    0x06d5  /* U+0443 CYRILLIC SMALL LETTER U */
#define XK_Cyrillic_ve                   0x06d7  /* U+0432 CYRILLIC SMALL LETTER VE */
#define XK_Cyrillic_shcha                0x06dd  /* U+0449 CYRILLIC SMALL LETTER SHCHA */
`;
