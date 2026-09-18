"""Build original, local SVG illustrations for the fictional demonstration catalog."""

from pathlib import Path

DEFS = """
<linearGradient id="metal" x2="1" y2="1"><stop stop-color="#f0f2f7"/><stop offset=".45" stop-color="#c0c8d5"/><stop offset="1" stop-color="#788498"/></linearGradient>
<linearGradient id="black" x2="1" y2="1"><stop stop-color="#454856"/><stop offset="1" stop-color="#10131d"/></linearGradient>
<linearGradient id="screen" x1="0" y1="1" x2="1" y2="0"><stop stop-color="#252951"/><stop offset=".45" stop-color="#6f62ac"/><stop offset="1" stop-color="#e9b2a7"/></linearGradient>
<linearGradient id="blue" x2="1" y2="1"><stop stop-color="#182f4d"/><stop offset=".55" stop-color="#547f9d"/><stop offset="1" stop-color="#b9d6cf"/></linearGradient>
<linearGradient id="lens" x2="1" y2="1"><stop stop-color="#455c78"/><stop offset=".4" stop-color="#172438"/><stop offset="1" stop-color="#050912"/></linearGradient>
<linearGradient id="silver" x2="1" y2="1"><stop stop-color="#fff"/><stop offset=".5" stop-color="#f0f0f3"/><stop offset="1" stop-color="#aeb8c8"/></linearGradient>
<radialGradient id="glow"><stop stop-color="#acb7cc" stop-opacity=".4"/><stop offset="1" stop-color="#acb7cc" stop-opacity="0"/></radialGradient>
<filter id="shadow" x="-.4" y="-.4" width="1.8" height="2"><feDropShadow dx="0" dy="12" stdDeviation="8" flood-color="#25334b" flood-opacity=".17"/></filter>
<pattern id="speaker" width="5" height="5" patternUnits="userSpaceOnUse"><circle cx="2" cy="2" r=".7" fill="#465161"/></pattern>
"""


def symbol(name, content):
    return f'<symbol id="{name}" viewBox="0 0 320 240"><ellipse cx="160" cy="214" rx="122" ry="18" fill="url(#glow)"/>{content}</symbol>'


def build():
    artwork = []
    artwork.append(
        symbol(
            "phone",
            """<g filter="url(#shadow)">
<g transform="rotate(-12 130 120)"><rect x="76" y="25" width="100" height="183" rx="19" fill="url(#metal)" stroke="#98a2b5"/>
<rect x="83" y="32" width="46" height="57" rx="13" fill="#cdd4df"/>
<g fill="#192232" stroke="#6e7b90" stroke-width="3"><circle cx="96" cy="46" r="8"/><circle cx="116" cy="60" r="8"/><circle cx="96" cy="74" r="8"/></g><circle cx="116" cy="42" r="3" fill="#fff5df"/></g>
<g transform="rotate(10 199 122)"><rect x="148" y="29" width="100" height="185" rx="19" fill="url(#black)" stroke="#657087"/>
<rect x="153" y="34" width="90" height="174" rx="14" fill="url(#screen)"/>
<path d="M156 149Q210 65 240 112V194Q208 147 156 197Z" fill="#e4c8d5" opacity=".48"/><path d="M155 169Q195 110 241 159V196Q195 179 156 204Z" fill="#403c7a" opacity=".6"/>
<rect x="182" y="39" width="33" height="9" rx="5" fill="#181d2b"/><rect x="184" y="199" width="31" height="3" rx="2" fill="#ffffff9c"/></g></g>""",
        )
    )
    artwork.append(
        symbol(
            "television",
            """<g filter="url(#shadow)"><path d="M87 192L71 220M234 192L250 220" stroke="#333b4a" stroke-width="8" stroke-linecap="round"/>
<rect x="29" y="39" width="262" height="161" rx="5" fill="url(#black)"/><rect x="35" y="45" width="250" height="147" rx="2" fill="url(#screen)"/>
<path d="M35 153Q105 35 185 108T285 70V192H35" fill="#c2adc6" opacity=".5"/><path d="M35 173Q128 90 197 151T285 113V192H35" fill="#292e60" opacity=".65"/>
<path d="M55 175Q119 131 194 170" fill="none" stroke="#edc5b2" stroke-width="2" opacity=".7"/><circle cx="160" cy="196" r="1.5" fill="#e7e8f0"/></g>""",
        )
    )
    keys = "".join(
        f'<rect x="{90 + c * 13}" y="{165 + r * 9}" width="10" height="6" rx="1" fill="#495465"/>'
        for r in range(3)
        for c in range(11)
    )
    artwork.append(
        symbol(
            "laptop",
            f"""<g filter="url(#shadow)"><rect x="63" y="37" width="194" height="129" rx="9" fill="url(#black)" stroke="#8d98a8"/>
<rect x="70" y="44" width="180" height="113" rx="3" fill="url(#blue)"/><path d="M70 126Q130 55 180 115T250 71V157H70" fill="#b5d6d5" opacity=".4"/>
<path d="M63 163H257L287 207Q289 214 280 214H40Q31 214 34 207Z" fill="url(#metal)"/><path d="M36 207H285L279 215H42Z" fill="#8995a8"/>{keys}
<rect x="137" y="192" width="47" height="15" rx="2" fill="#b9c3d2" stroke="#98a4b5"/><circle cx="160" cy="40" r="1.3" fill="#bdcbd8"/></g>""",
        )
    )
    artwork.append(
        symbol(
            "tablet",
            """<g transform="rotate(-8 160 125)" filter="url(#shadow)"><rect x="48" y="38" width="224" height="163" rx="16" fill="url(#black)" stroke="#8190a3" stroke-width="2"/>
<rect x="57" y="47" width="206" height="145" rx="8" fill="url(#screen)"/><path d="M58 142Q120 74 180 123T263 94V191H58" fill="#e5b8bc" opacity=".55"/>
<path d="M58 176Q165 101 263 159V191H58" fill="#545493"/><circle cx="160" cy="42" r="2" fill="#626d85"/>
<rect x="91" y="208" width="182" height="7" rx="3.5" fill="url(#silver)" stroke="#bcc4d3"/></g>""",
        )
    )
    artwork.append(
        symbol(
            "monitor",
            """<g filter="url(#shadow)"><path d="M151 179H169L177 214H144Z" fill="url(#metal)"/><path d="M121 211H199L216 220H103Z" fill="url(#black)"/>
<rect x="29" y="34" width="262" height="152" rx="7" fill="url(#black)"/><rect x="35" y="40" width="250" height="137" rx="3" fill="url(#blue)"/>
<path d="M35 155L112 69L155 126L222 63L285 140V177H35" fill="#7199aa"/><path d="M35 170L123 115L183 158L230 109L285 169V177H35" fill="#d2dad1" opacity=".6"/>
<path d="M42 174H277" stroke="#95d4ce" stroke-width="2"/></g>""",
        )
    )
    artwork.append(
        symbol(
            "audio",
            """<g transform="rotate(-13 160 124)" filter="url(#shadow)"><path d="M78 141V113C78 21 241 21 241 113V141" fill="none" stroke="#303849" stroke-width="22"/>
<path d="M78 123V109C78 31 241 31 241 109V123" fill="none" stroke="#687589" stroke-width="9"/>
<path d="M82 111V164M237 111V164" stroke="#9aabbd" stroke-width="8"/>
<rect x="63" y="119" width="55" height="91" rx="24" fill="url(#black)" stroke="#748196"/>
<rect x="77" y="125" width="31" height="78" rx="15" fill="#515d70"/><rect x="205" y="119" width="55" height="91" rx="24" fill="url(#black)" stroke="#748196"/>
<rect x="214" y="125" width="31" height="78" rx="15" fill="#515d70"/><path d="M240 148V167" stroke="#b9c6d9" stroke-width="2"/></g>""",
        )
    )
    artwork.append(
        symbol(
            "watch",
            """<g transform="rotate(16 160 120)" filter="url(#shadow)"><rect x="128" y="5" width="64" height="228" rx="26" fill="#404a5f"/>
<path d="M136 20H184M136 30H184M136 204H184M136 214H184" stroke="#667288" stroke-width="2"/>
<rect x="110" y="61" width="100" height="119" rx="29" fill="url(#metal)"/><rect x="117" y="67" width="86" height="107" rx="24" fill="#151c2c"/>
<rect x="210" y="97" width="8" height="18" rx="4" fill="#7a889c"/>
<circle cx="160" cy="119" r="30" stroke="#e8a082" fill="none" stroke-width="5" stroke-dasharray="154 35"/>
<circle cx="160" cy="119" r="21" stroke="#abbab9" fill="none" stroke-width="4" stroke-dasharray="101 32"/>
<path d="M160 99V120L171 132" stroke="#fff" stroke-width="3" fill="none" stroke-linecap="round"/><circle cx="160" cy="119" r="3" fill="#fff"/></g>""",
        )
    )
    artwork.append(
        symbol(
            "console",
            """<g filter="url(#shadow)"><path d="M119 27Q153 36 188 27L206 197H110Z" fill="#222d40"/><path d="M116 23L140 36L136 202L101 211Z" fill="url(#silver)"/>
<path d="M191 23L174 38L180 203L214 211Z" fill="url(#silver)"/><path d="M141 39L138 198M174 40L179 198" stroke="#648ba6" stroke-width="3"/>
<path d="M84 143Q94 137 117 146H158Q182 137 192 147L211 194Q214 213 195 211L172 191H109L86 211Q65 214 69 196Z" fill="url(#silver)" stroke="#a5b1c2"/>
<rect x="118" y="147" width="41" height="24" rx="5" fill="#303b4e"/><circle cx="116" cy="184" r="11" fill="#2b364b"/><circle cx="165" cy="184" r="11" fill="#2b364b"/>
<path d="M94 154V174M84 164H104" stroke="#303b4e" stroke-width="5"/>
<g fill="#4c5c75"><circle cx="181" cy="157" r="3"/><circle cx="181" cy="172" r="3"/><circle cx="174" cy="165" r="3"/><circle cx="188" cy="165" r="3"/></g></g>""",
        )
    )
    artwork.append(
        symbol(
            "camera",
            """<g filter="url(#shadow)"><path d="M70 86H114L131 62H187L199 82H247Q262 83 263 100V179Q263 194 248 194H68Q54 194 54 180V103Q54 88 70 86Z" fill="url(#black)"/>
<rect x="61" y="97" width="48" height="88" rx="8" fill="#404958"/><rect x="72" y="81" width="29" height="10" rx="4" fill="#656f80"/><rect x="216" y="77" width="27" height="9" rx="4" fill="#505c70"/>
<circle cx="167" cy="139" r="63" fill="#353f51" stroke="#808b9d" stroke-width="2"/><circle cx="167" cy="139" r="54" fill="#111c30" stroke="#53617a" stroke-width="4"/>
<circle cx="167" cy="139" r="43" fill="url(#lens)" stroke="#6c809b" stroke-width="2"/><circle cx="167" cy="139" r="30" fill="#081329" stroke="#354764" stroke-width="2"/>
<ellipse cx="154" cy="125" rx="14" ry="10" fill="#85b2c6" opacity=".32"/><rect x="218" y="97" width="18" height="11" rx="3" fill="#b1bcd0"/></g>""",
        )
    )
    pods = "".join(
        f'<g transform="translate({x} {y}) scale({scale})"><rect x="0" y="0" width="77" height="146" rx="22" fill="url(#silver)" stroke="#c4cbd6"/><ellipse cx="38" cy="16" rx="27" ry="8" fill="#c4ccd9"/><rect x="5" y="94" width="67" height="34" rx="9" fill="url(#speaker)" opacity=".45"/><circle cx="38" cy="136" r="2.5" fill="#55a892"/></g>'
        for x, y, scale in [(41, 58, 0.8), (194, 58, 0.8), (117, 45, 1.1)]
    )
    artwork.append(symbol("network", f'<g filter="url(#shadow)">{pods}</g>'))
    out = (
        '<svg xmlns="http://www.w3.org/2000/svg"><defs>'
        + DEFS
        + "</defs>"
        + "".join(artwork)
        + "</svg>"
    )
    destination = Path(__file__).resolve().parents[1] / "static/images/products.svg"
    destination.write_text(out, encoding="utf-8")


if __name__ == "__main__":
    build()
