import QtQuick
import ".."

// 4x3 numeric pad: 1-9, +, 0, backspace. "+" is accepted only as the first character; a long press on
// backspace clears. The pad owns `value`; the parent reads it and calls clear() once it has been used.
Item {
    id: root
    property string value: ""
    property bool allowPlus: true
    property int maxLength: 16
    readonly property int keyW: 88
    readonly property int keyH: 72
    readonly property int gap: 12

    implicitWidth: keyW * 3 + gap * 2
    implicitHeight: keyH * 4 + gap * 3

    function press(k) {
        if (k === "+") {
            if (!root.allowPlus || root.value.length > 0) return
        } else if (!/^[0-9]$/.test(k)) {
            return
        }
        if (root.value.length >= root.maxLength) return
        root.value = root.value + k
    }
    function backspace() { root.value = root.value.slice(0, -1) }
    function clear() { root.value = "" }

    Grid {
        columns: 3
        rowSpacing: root.gap
        columnSpacing: root.gap
        Repeater {
            model: ["1", "2", "3", "4", "5", "6", "7", "8", "9", "+", "0", "⌫"]
            delegate: Rectangle {
                id: key
                required property string modelData
                readonly property bool isBack: modelData === "⌫"
                readonly property bool usable: modelData === "+" ? (root.allowPlus && root.value.length === 0)
                                                                 : true
                width: root.keyW
                height: root.keyH
                radius: Theme.radiusInset
                color: ma.pressed ? Qt.rgba(1, 1, 1, 0.20) : Qt.rgba(1, 1, 1, 0.08)
                border.width: 1
                border.color: Theme.hairline
                opacity: usable ? 1 : 0.35
                Text {
                    anchors.centerIn: parent
                    text: key.modelData
                    textFormat: Text.PlainText
                    color: Theme.text
                    font.family: Theme.family
                    font.pixelSize: 32
                    font.features: { "tnum": 1 }
                }
                MouseArea {
                    id: ma
                    anchors.fill: parent
                    enabled: key.usable
                    onClicked: key.isBack ? root.backspace() : root.press(key.modelData)
                    onPressAndHold: if (key.isBack) root.clear()
                }
            }
        }
    }
}
