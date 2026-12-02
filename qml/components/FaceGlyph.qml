import QtQuick
import ".."

// Our face-scan mark: corner brackets, dot eyes, a short smile, and a scan line.
// The line sits still unless a Face ID scan is running.
Item {
    id: root
    property color color: Theme.iconInk
    property real stroke: 1.6
    property int size: 32
    property bool scanning: false
    property real scanT: 0.5
    width: size
    height: size

    NumberAnimation on scanT {
        running: root.scanning
        from: 0.22
        to: 0.78
        duration: 1600
        loops: Animation.Infinite
        easing.type: Easing.InOutSine
    }

    Canvas {
        id: canvas
        anchors.fill: parent
        onPaint: {
            var ctx = getContext("2d")
            var w = width
            var h = height
            ctx.reset()
            ctx.clearRect(0, 0, w, h)
            var u = w / 24
            ctx.strokeStyle = root.color
            ctx.lineWidth = Math.max(1, root.stroke * u)
            ctx.lineCap = "round"
            ctx.lineJoin = "round"

            function arm(x, y, hx, hy) {
                ctx.beginPath()
                ctx.moveTo(x + hx, y)
                ctx.lineTo(x + (hx > 0 ? u * 2.2 : -u * 2.2), y)
                ctx.quadraticCurveTo(x, y, x, y + (hy > 0 ? u * 2.2 : -u * 2.2))
                ctx.lineTo(x, y + hy)
                ctx.stroke()
            }
            arm(u * 3.2, u * 3.2, u * 5, u * 5)
            arm(u * 20.8, u * 3.2, -u * 5, u * 5)
            arm(u * 3.2, u * 20.8, u * 5, -u * 5)
            arm(u * 20.8, u * 20.8, -u * 5, -u * 5)

            ctx.beginPath()
            ctx.arc(u * 9.1, u * 10.2, u * 1.15, 0, Math.PI * 2)
            ctx.stroke()
            ctx.beginPath()
            ctx.arc(u * 14.9, u * 10.2, u * 1.15, 0, Math.PI * 2)
            ctx.stroke()

            ctx.beginPath()
            ctx.moveTo(u * 9.4, u * 15.6)
            ctx.quadraticCurveTo(u * 12, u * 17.1, u * 14.6, u * 15.6)
            ctx.stroke()

            var y = u * (6.5 + root.scanT * 11)
            ctx.beginPath()
            ctx.moveTo(u * 6.2, y)
            ctx.lineTo(u * 17.8, y)
            ctx.stroke()
        }
    }

    onColorChanged: canvas.requestPaint()
    onScanTChanged: canvas.requestPaint()
    onScanningChanged: canvas.requestPaint()
    onWidthChanged: canvas.requestPaint()
    onHeightChanged: canvas.requestPaint()
}
