Option Strict On

Imports System
Imports System.Collections.Generic
Imports System.Globalization
Imports System.IO
Imports System.Text.RegularExpressions
Imports System.Xml
Imports NXOpen
Imports NXOpen.Annotations
Imports NXOpen.Assemblies
Imports NXOpen.Drawings
Imports NXOpen.Features
Imports NXOpen.Positioning
Imports NXOpen.UF
Imports NXOpen.Utilities

Module CadMcpNX
    Private Const Thickness As String = "CADMCP_Thickness"
    Private Const DiameterPrefix As String = "CADMCP_Dia_"
    Private Const ShaftLength As String = "CADMCP_ShaftL"
    Private Const ShaftDiameter As String = "CADMCP_ShaftD"
    Private Const ShaftBoreDiameter As String = "CADMCP_BoreD1"
    Private Const ShaftHasBore As String = "CADMCP_ShaftHasBore"
    Private Const PartProfile As String = "CADMCP_PartProfile"
    Private Const ShaftIndex As String = "CADMCP_ShaftIndex"
    Private Const ReleaseAttribute As String = "CADMCP_NX_RELEASE"
    Private Const HoleGroupAttribute As String = "CADMCP_HOLE_GROUP"
    Private Const HoleParameterAttribute As String = "CADMCP_HOLE_PARAMETER"
    Private Const InstanceAttribute As String = "CADMCP_ASM_INSTANCE"
    Private Const DrawingRef As String = "CADMCP_DRAWING_REF"
    Private Const DrawingKind As String = "CADMCP_DRAWING_KIND"
    Private Const DrawingView As String = "CADMCP_DRAWING_VIEW"
    Private Const DrawingPlateOrdinate As String = "CADMCP_DRAWING_PLATE_ORDINATE"
    Private Const DrawingShaft As String = "CADMCP_DRAWING_SHAFT"
    Private Const ShaftDrawingDims As String = "CADMCP_DRAWING_SHAFT_DIMS"
    Private Const ShaftDrawingRefs As String = "CADMCP_DRAWING_SHAFT_REFS"
    Private Const ShaftDrawingFits As String = "CADMCP_DRAWING_SHAFT_FITS"
    Private Const ShaftDrawingBreaks As String = "CADMCP_DRAWING_SHAFT_BREAKS"
    Private Const DrawingLists As String = "CADMCP_DRAWING_LISTS"
    Private Const DrawingBalloons As String = "CADMCP_DRAWING_BALLOONS"
    Private Const BalloonItem As String = "CADMCP_BALLOON_ITEM"
    Private Const PlistGrowUp As Integer = 1 ' UF_PLIST_grow_direction_up
    Private Const IdCircle As Integer = 1 ' UF_DRF_sym_circle
    Private Const WithLeader As Integer = 2 ' UF_DRF_with_leader
    Private Const AttachObject As Integer = 1 ' UF_DRF_leader_attach_object
    Private Const CylindricalFace As Integer = 16 ' UF_MODL_ask_face_data surface code
    Private Const PlanarFace As Integer = 22
    Private ReadOnly Culture As CultureInfo = CultureInfo.InvariantCulture

    Public Sub Main()
        Dim responsePath As String = System.Environment.GetEnvironmentVariable("CADMCP_NX_RESPONSE")
        Dim response As New XmlDocument()
        Dim result As XmlElement = response.CreateElement("result")
        response.AppendChild(result)
        Try
            Dim requestDoc As New XmlDocument()
            requestDoc.XmlResolver = Nothing
            requestDoc.Load(System.Environment.GetEnvironmentVariable("CADMCP_NX_REQUEST"))
            Dim request As XmlElement = requestDoc.DocumentElement
            result.SetAttribute("op", request.Name)
            Dim active As Session = Session.GetSession()
            If request.Name = "probe" Then
                result.SetAttribute("revision", active.GetEnvironmentVariableValue("UGII_VERSION"))
            Else
                Execute(active, UFSession.GetUFSession(), request, result)
            End If
        Catch ex As NXException
            result.SetAttribute("error", ex.Message)
            result.SetAttribute("code", ex.ErrorCode.ToString(Culture))
        Catch ex As Exception
            result.SetAttribute("error", ex.Message)
        End Try
        response.Save(responsePath)
    End Sub

    Private Sub Execute(active As Session, uf As UFSession, request As XmlElement, result As XmlElement)
        If request.Name = "build_drawing" Then
            Dim drawing As Part = BuildDrawing(active, uf, request)
            ReportDrawing(uf, drawing, request.GetAttribute("package"), result)
            SavePart(drawing)
            Return
        End If
        If request.Name = "build" OrElse request.Name = "build_shaft" OrElse request.Name = "build_assembly" Then
            Dim created As Part
            Select Case request.Name
                Case "build"
                    created = BuildPlate(active, uf, request)
                Case "build_shaft"
                    created = BuildShaft(active, uf, request)
                Case Else
                    created = BuildAssembly(active, request)
            End Select
            UpdatePart(active)
            If request.Name = "build_assembly" Then
                ReportAssembly(created, uf, request.GetAttribute("package"), result)
            Else
                MeasurePart(created, uf, result)
            End If
            SavePart(created)
            Return
        End If

        Dim inputPath As String = request.GetAttribute("source")
        Dim package As String = Path.GetDirectoryName(Path.GetFullPath(inputPath))
        ConfigureLoad(active, package)
        Dim loadStatus As PartLoadStatus = Nothing
        Dim opened As BasePart = active.Parts.OpenBaseDisplay(inputPath, loadStatus)
        Try
            If loadStatus.NumberUnloadedParts <> 0 OrElse
                    Not String.Equals(Path.GetFullPath(opened.FullPath), Path.GetFullPath(inputPath), StringComparison.OrdinalIgnoreCase) Then
                Throw New InvalidOperationException("NX did not open the requested document and all of its references")
            End If
        Finally
            loadStatus.Dispose()
        End Try
        result.SetAttribute("generated_by", AttributeText(opened, ReleaseAttribute))
        Dim part As Part = DirectCast(opened, Part)
        Dim root As Component = part.ComponentAssembly.RootComponent
        Dim isAssembly As Boolean = root IsNot Nothing AndAlso root.GetChildren().Length <> 0
        Dim isDrawing As Boolean = part.DraftingDrawingSheets.ToArray().Length <> 0
        result.SetAttribute("kind", If(isDrawing, "drawing", If(isAssembly, "assembly", "part")))
        result.SetAttribute("name", part.Leaf)
        Dim shaft As Boolean = AttributeText(part, PartProfile) = "shaft"
        If shaft Then result.SetAttribute("profile", "shaft")
        If isAssembly Then
            RequirePackage(root, package)
            If request.Name = "identify" Then ReportComponents(root, result)
        End If
        If request.Name = "identify" Then Return
        If part.PartUnits <> BasePart.Units.Millimeters Then
            Throw New InvalidOperationException("This NX operation requires a metric native document")
        End If
        If isDrawing Then
            Select Case request.Name
                Case "stamp_drawing"
                    StampDrawing(active, uf, part, request)
                    ReportDrawing(uf, part, package, result)
                    SavePart(part)
                Case "revise_plate_drawing"
                    RevisePlateDrawing(active, uf, part, request)
                    ReportDrawing(uf, part, package, result)
                    SavePart(part)
                Case "read", "regenerate", "refresh", "pdf"
                    If request.Name <> "read" Then UpdateDrawing(active, uf, part)
                    If request.Name = "refresh" Then UpdateShaftFits(active, part, request)
                    ReportDrawing(uf, part, package, result)
                    If request.Name = "refresh" Then RequireSaved(part.SaveAs(request.GetAttribute("output")))
                    If request.Name = "pdf" Then ExportPDF(part, request)
                Case Else
                    Throw New InvalidOperationException("Unsupported operation for an NX drawing: " & request.Name)
            End Select
            Return
        End If
        If isAssembly Then
            Select Case request.Name
                Case "read", "regenerate", "refresh"
                    If request.Name <> "read" Then UpdatePart(active)
                    ReportAssembly(part, uf, package, result)
                    If request.Name = "refresh" Then RequireSaved(part.SaveAs(request.GetAttribute("output")))
                Case "interference"
                    ReportInterference(active, uf, root, result)
                Case "step"
                    ExportStep(active, request)
                Case Else
                    Throw New InvalidOperationException("Unsupported operation for an NX assembly: " & request.Name)
            End Select
            Return
        End If
        Select Case request.Name
            Case "read"
                MeasurePart(part, uf, result)
            Case "regenerate"
                UpdatePart(active)
                MeasurePart(part, uf, result)
            Case "edit"
                If result.GetAttribute("generated_by") <> request.GetAttribute("version") Then
                    Throw New InvalidOperationException("This part belongs to a different NX release or was created externally")
                End If
                For Each position As XmlElement In request.SelectNodes("hole_position")
                    If shaft Then Throw New InvalidOperationException("A coaxial bore cannot move off the shaft axis")
                    MovePlateHole(part, position)
                Next
                For Each variable As XmlElement In request.SelectNodes("variable")
                    Dim expression As Expression = part.Expressions.FindObject(variable.GetAttribute("name"))
                    If Not Editable(expression) Then Throw New InvalidOperationException("Invalid NX editable variable: " & expression.Name)
                    Dim value As Double = Number(variable, "value")
                    If Double.IsNaN(value) OrElse Double.IsInfinity(value) OrElse value <= 0 Then
                        Throw New InvalidOperationException("NX dimension variables must be finite and positive")
                    End If
                    part.Expressions.Edit(expression, FormatNumber(value))
                Next
                UpdatePart(active)
                MeasurePart(part, uf, result)
                SavePart(part)
            Case "step"
                If shaft Then MeasurePart(part, uf, result)
                ExportStep(active, request)
            Case Else
                Throw New InvalidOperationException("Unknown NX operation: " & request.Name)
        End Select
    End Sub

    Private Sub MovePlateHole(part As Part, position As XmlElement)
        Dim feature As Feature = part.Features.FindObject(position.GetAttribute("id"))
        If feature Is Nothing OrElse feature.Suppressed OrElse feature.Name <> position.GetAttribute("feature") OrElse
                Not Regex.IsMatch(feature.Name, "^Hole_[1-9][0-9]*_[1-9][0-9]*$") OrElse
                AttributeText(feature, HoleGroupAttribute) = "" OrElse
                Not AttributeText(feature, HoleParameterAttribute).StartsWith(DiameterPrefix, StringComparison.Ordinal) Then
            Throw New InvalidOperationException("NX plate hole is missing or has changed identity")
        End If
        Dim x As Double = Number(position, "x")
        Dim y As Double = Number(position, "y")
        If Double.IsNaN(x) OrElse Double.IsInfinity(x) OrElse Double.IsNaN(y) OrElse Double.IsInfinity(y) Then
            Throw New InvalidOperationException("NX hole positions must be finite")
        End If
        Dim builder As HoleFeatureBuilder = part.Features.CreateHoleFeatureBuilder(feature)
        Try
            ' Through-face and diameter settings belong to the existing hole.
            Dim old As Point3d = builder.HoleLocation
            builder.HoleLocation = New Point3d(x, y, old.Z)
            Dim edited As Feature = builder.CommitFeature()
            If edited Is Nothing OrElse edited.Tag <> feature.Tag Then
                Throw New InvalidOperationException("NX replaced the original plate hole")
            End If
        Finally
            builder.Destroy()
        End Try
    End Sub

    Private Sub ConfigureLoad(active As Session, package As String)
        Dim options As LoadOptions = active.Parts.LoadOptions
        options.ComponentLoadMethod = LoadOptions.LoadMethod.SearchDirectories
        options.SetSearchDirectories(New String() {package}, New Boolean() {False})
        options.ComponentsToLoad = LoadOptions.LoadComponents.All
        options.PartLoadOption = LoadOptions.LoadOption.FullyLoad
        options.ReferenceSetOverride = False
        options.AllowSubstitution = False
        options.AbortOnFailure = True
    End Sub

    Private Function BuildDrawing(active As Session, uf As UFSession, request As XmlElement) As Part
        Dim folder As String = request.GetAttribute("package")
        ConfigureLoad(active, folder)
        Dim part As Part = NewModel(active, request)
        Dim modelPath As String = request.GetAttribute("source")
        Dim identity As New Matrix3x3 With {.Xx = 1.0, .Yy = 1.0, .Zz = 1.0}
        Dim status As PartLoadStatus = Nothing
        Dim master As Component = part.ComponentAssembly.AddComponent(modelPath, "Entire Part", "CADMCP_MASTER",
                                                                        New Point3d(0, 0, 0), identity, -1, status)
        Try
            If master Is Nothing OrElse status.NumberUnloadedParts <> 0 OrElse Not SamePath(PrototypePath(master), modelPath) Then
                Throw New InvalidOperationException("NX did not load the planned drawing master model")
            End If
        Finally
            status.Dispose()
        End Try
        part.ComponentAssembly.SetEntirePartRefset(master)
        RequirePackage(part.ComponentAssembly.RootComponent, folder)

        Dim paper As Double() = ReadValues(request, "size")
        Dim projection As DrawingSheet.ProjectionAngleType = If(request.GetAttribute("projection") = "first_angle",
            DrawingSheet.ProjectionAngleType.FirstAngle, DrawingSheet.ProjectionAngleType.ThirdAngle)
        Dim sheet As DraftingDrawingSheet = part.DraftingDrawingSheets.InsertSheet(request.GetAttribute("sheet"),
            DrawingSheet.Unit.Millimeters, paper(0), paper(1), Number(request, "scale"), 1.0, projection)
        sheet.Open()
        Dim midpoint As Double() = ReadValues(request, "midpoint")
        Dim views As New Dictionary(Of String, DraftingView)(StringComparer.Ordinal)
        For Each entry As XmlElement In request.SelectNodes("view")
            Dim kind As String = entry.GetAttribute("kind")
            Dim modelName As String = If(entry.HasAttribute("model_view"), entry.GetAttribute("model_view"),
                If(kind = "iso", "Isometric", Culture.TextInfo.ToTitleCase(kind)))
            Dim orientation As ModelingView = part.ModelingViews.FindObject(modelName)
            Dim viewTag As Tag = Tag.Null
            Dim info As UFDraw.ViewInfo
            uf.Draw.InitializeViewInfo(info)
            info.view_scale = Number(entry, "scale")
            info.use_ref_pt = False
            Dim target As Double() = ReadValues(entry, "origin")
            uf.Draw.ImportView(sheet.Tag, orientation.Tag, target, info, viewTag)
            Dim view As DraftingView = DirectCast(NXObjectManager.Get(viewTag), DraftingView)
            view.SetUserAttribute(DrawingView, -1, kind, Update.Option.Later)
            uf.Draw.UpdateOneView(sheet.Tag, viewTag)
            If entry.GetAttribute("shaft") = "true" Then OrientShaftView(uf, sheet, viewTag)
            CheckViewFrame(uf, sheet, viewTag, entry, midpoint)
            views.Add(kind, view)
        Next

        Dim centerline As XmlElement = TryCast(request.SelectSingleNode("centerline"), XmlElement)
        Dim sections As XmlNodeList = request.SelectNodes("view[shaft_section]")
        If centerline IsNot Nothing AndAlso sections.Count <> 0 Then
            AddShaftCenterline(uf, part, master, views(centerline.GetAttribute("view")), centerline)
        End If
        Dim sectionViews As New HashSet(Of String)(StringComparer.Ordinal)
        For Each entry As XmlElement In sections
            Dim name As String = entry.GetAttribute("kind")
            AddShaftSection(uf, part, sheet, views(name), DirectCast(entry.SelectSingleNode("shaft_section"), XmlElement))
            sectionViews.Add(name)
        Next

        Dim selections As New Dictionary(Of String, List(Of DraftAnchor))(StringComparer.Ordinal)
        Dim origins As New Dictionary(Of String, Tag)(StringComparer.Ordinal)
        Dim dimensionRefs As New List(Of String)()
        Dim referenceDims As New List(Of String)()
        Dim shaftFits As New List(Of String)()
        Dim drawnDimensions As New List(Of KeyValuePair(Of Dimension, XmlElement))()
        For Each entry As XmlElement In request.SelectNodes("dimension")
            Dim viewName As String = entry.GetAttribute("view")
            If Not selections.ContainsKey(viewName) Then selections.Add(viewName, DrawingAnchors(uf, views(viewName), sectionViews.Contains(viewName)))
            Dim dimension As Dimension = AddDrawingDimension(uf, entry, selections(viewName), origins)
            drawnDimensions.Add(New KeyValuePair(Of Dimension, XmlElement)(dimension, entry))
            dimensionRefs.Add(entry.GetAttribute("ref"))
            If entry.GetAttribute("prefix") = "(" Then referenceDims.Add(entry.GetAttribute("ref"))
            Dim fit As XmlElement = TryCast(entry.SelectSingleNode("fit"), XmlElement)
            If fit IsNot Nothing Then shaftFits.Add(entry.GetAttribute("ref") & "=" & fit.GetAttribute("code") & ":" & fit.GetAttribute("mode"))
        Next
        If centerline IsNot Nothing Then
            If sections.Count = 0 Then AddShaftCenterline(uf, part, master, views(centerline.GetAttribute("view")), centerline)
            part.SetUserAttribute(DrawingShaft, -1, "true", Update.Option.Later)
            part.SetUserAttribute(ShaftDrawingDims, -1, String.Join(" ", dimensionRefs), Update.Option.Later)
            part.SetUserAttribute(ShaftDrawingRefs, -1, String.Join(" ", referenceDims), Update.Option.Later)
            part.SetUserAttribute(ShaftDrawingFits, -1, String.Join(" ", shaftFits), Update.Option.Later)
        End If
        For Each entry As XmlElement In request.SelectNodes("view[break]")
            Dim view As DraftingView = views(entry.GetAttribute("kind"))
            AddShaftViewBreaks(uf, part, sheet, view, entry)
            For Each annotation As KeyValuePair(Of Dimension, XmlElement) In drawnDimensions
                If annotation.Value.GetAttribute("view") <> entry.GetAttribute("kind") Then Continue For
                Dim point As Double() = DrawingPoint(annotation.Value)
                annotation.Key.AnnotationOrigin = New Point3d(point(0), point(1), point(2))
            Next
        Next
        Dim table As XmlElement = TryCast(request.SelectSingleNode("bom"), XmlElement)
        If table IsNot Nothing Then BuildPartsList(uf, master, table)
        part.SetUserAttribute(DrawingLists, -1, If(table Is Nothing, "0", "1"), Update.Option.Later)
        Dim balloons As XmlNodeList = request.SelectNodes("balloon")
        For Each entry As XmlElement In balloons
            Dim viewName As String = entry.GetAttribute("view")
            If Not selections.ContainsKey(viewName) Then selections.Add(viewName, DrawingAnchors(uf, views(viewName)))
            AddBalloon(uf, master, entry, selections(viewName))
        Next
        part.SetUserAttribute(DrawingBalloons, -1, balloons.Count.ToString(Culture), Update.Option.Later)
        For Each entry As XmlElement In request.SelectNodes("note")
            Dim noteTag As Tag = Tag.Null
            uf.Drf.CreateNote(1, New String() {"CADMCP"}, DrawingPoint(entry), 0, noteTag)
            Dim note As Note = DirectCast(NXObjectManager.Get(noteTag), Note)
            note.SetText(NoteLines(entry))
            note.SetUserAttribute(DrawingKind, -1, entry.GetAttribute("kind"), Update.Option.Later)
        Next
        Dim revision As XmlElement = TryCast(request.SelectSingleNode("revision_table"), XmlElement)
        If revision IsNot Nothing Then WriteRevisionTable(uf, part, revision)
        UpdatePart(active)
        Return part
    End Function

    Private Function NoteLines(entry As XmlElement) As String()
        Dim lines As New List(Of String)()
        For Each line As XmlElement In entry.SelectNodes("line")
            lines.Add(line.InnerText)
        Next
        Return lines.ToArray()
    End Function

    Private Sub StampDrawing(active As Session, uf As UFSession, part As Part, request As XmlElement)
        Dim title As XmlElement = DirectCast(request.SelectSingleNode("title"), XmlElement)
        Dim owner As Note = Nothing
        Dim legacy As Note = Nothing
        For Each note As Note In part.Notes
            Select Case AttributeText(note, DrawingKind)
                Case "title"
                    If owner IsNot Nothing Then Throw New InvalidOperationException("NX has multiple managed title notes")
                    owner = note
                Case "revisions"
                    Dim lines As String() = note.GetText()
                    If legacy IsNot Nothing OrElse lines.Length = 0 OrElse lines(0) <> request.GetAttribute("legacy_heading") Then
                        Throw New InvalidOperationException("NX has an ambiguous legacy revision note")
                    End If
                    legacy = note
            End Select
        Next
        If owner Is Nothing OrElse owner.JournalIdentifier <> title.GetAttribute("id") Then
            Throw New InvalidOperationException("NX could not find the original title note")
        End If
        owner.SetText(NoteLines(title))
        part.DraftingDrawingSheets.ToArray()(0).Open()
        WriteRevisionTable(uf, part, DirectCast(request.SelectSingleNode("revision_table"), XmlElement))
        If legacy IsNot Nothing AndAlso active.UpdateManager.AddToDeleteList(legacy) <> 0 Then
            Throw New InvalidOperationException("NX could not remove the superseded revision note")
        End If
        UpdatePart(active)
    End Sub

    Private Sub AddShaftSection(uf As UFSession, part As Part, sheet As DraftingDrawingSheet, view As DraftingView, section As XmlElement)
        Dim corners As New List(Of Point3d)()
        For Each corner As XmlElement In section.SelectNodes("corner")
            Dim coords(2) As Double
            uf.View.MapDrawingToModel(view.Tag, ReadValues(corner, "point"), coords)
            corners.Add(New Point3d(0.0, coords(1), coords(2)))
        Next
        If corners.Count <> 4 Then Throw New InvalidOperationException("NX shaft section needs a closed rectangular boundary")

        Dim edges(corners.Count - 1) As Line
        Dim curves(corners.Count - 1) As Tag
        Dim construction(corners.Count - 1) As Boolean
        For index As Integer = 0 To corners.Count - 1
            edges(index) = part.Curves.CreateLine(corners(index), corners((index + 1) Mod corners.Count))
            uf.View.ConvertToView(view.Tag, edges(index).Tag)
            curves(index) = edges(index).Tag
        Next
        Dim floor As Double() = ReadValues(section, "floor")
        Dim point As Point = part.Points.CreatePoint(New Point3d(floor(0), floor(1), floor(2)))
        Dim data As New UFDraw.BreakoutData With {.base_point = point.Tag, .extrusion_vector = Tag.Null,
            .num_curves = curves.Length, .curves = curves, .const_status = construction,
            .cut_thru_model = False, .hidden_line_hatching = False}
        Dim cut As Tag = Tag.Null
        view.Style.Section.CrossHatch = True
        uf.Draw.CreateBreakout(view.Tag, data, cut)
        If cut = Tag.Null Then Throw New InvalidOperationException("NX did not create the longitudinal shaft section")
        point.Blank()
        For Each edge As Line In edges
            edge.Blank()
        Next
        uf.Draw.UpdateOneView(sheet.Tag, view.Tag)
    End Sub

    Private Function BrokenPieces(uf As UFSession, view As DraftingView) As DraftingView()
        If Not view.IsBroken Then Return New DraftingView() {view}
        Dim pieces As DraftingView() = Nothing
        view.GetBrokenViewInternalViews(pieces)
        If pieces Is Nothing OrElse pieces.Length < 2 Then Throw New InvalidOperationException("NX returned no retained broken-view pieces")
        Array.Sort(pieces, Function(a As DraftingView, b As DraftingView) LeftBorder(uf, a).CompareTo(LeftBorder(uf, b)))
        Return pieces
    End Function

    Private Function DrawingViews(uf As UFSession, sheet As DraftingDrawingSheet) As List(Of DraftingView)
        Dim views As DraftingView() = sheet.GetDraftingViews()
        Dim internalViews As New HashSet(Of Tag)()
        For Each view As DraftingView In views
            If view.IsDecoration Then
                internalViews.Add(view.Tag)
            ElseIf view.IsBroken AndAlso AttributeText(view, DrawingView) <> "" Then
                Dim master As DraftingView = view.GetBrokenViewMaster()
                If master IsNot Nothing AndAlso master.Tag <> view.Tag Then
                    internalViews.Add(view.Tag)
                    Continue For
                End If
                For Each piece As DraftingView In BrokenPieces(uf, view)
                    If piece.Tag <> view.Tag Then internalViews.Add(piece.Tag)
                Next
            End If
        Next
        Dim reported As New List(Of DraftingView)()
        For Each view As DraftingView In views
            If Not internalViews.Contains(view.Tag) Then reported.Add(view)
        Next
        Return reported
    End Function

    Private Function LeftBorder(uf As UFSession, view As DraftingView) As Double
        Dim border(3) As Double
        uf.Draw.AskViewBorders(view.Tag, border)
        Return border(0)
    End Function

    Private Function AxialProjection(uf As UFSession, view As DraftingView, z As Double) As Double()
        Return Project(uf, view.Tag, New Double() {0.0, 0.0, z})
    End Function

    Private Sub AddShaftViewBreaks(uf As UFSession, part As Part, sheet As DraftingDrawingSheet, view As DraftingView, entry As XmlElement)
        Dim cuts As XmlNodeList = entry.SelectNodes("break")
        Dim recorded As New List(Of String)()
        ' Create the rightmost break first. All subsequent break anchors are in the leftmost remaining piece.
        For index As Integer = cuts.Count - 1 To 0 Step -1
            Dim cut As XmlElement = DirectCast(cuts(index), XmlElement)
            Dim a As Double = Number(cut, "start")
            Dim b As Double = Number(cut, "end")
            Dim piece As DraftingView = BrokenPieces(uf, view)(0)
            Dim first As Double() = AxialProjection(uf, piece, a)
            Dim second As Double() = AxialProjection(uf, piece, b)
            Dim builder As BrokenViewBuilder = part.DraftingViews.CreateBrokenViewBuilder(Nothing)
            Try
                builder.MasterView.Value = view
                builder.BreakType = BrokenViewBuilder.TypeBreak.Regular
                builder.DirectionType = BrokenViewBuilder.TypeDirection.Parallel
                builder.BreakLineType = BrokenViewBuilder.BreakLineStyle.SolidRod
                builder.BreakVisibility = True
                builder.Suppress = False
                builder.IsBreakLine1Associative = False
                builder.IsBreakLine2Associative = False
                builder.Repetition = 1
                builder.BreakLine1Anchor = part.Points.CreatePoint(New Point3d(first(0), first(1), 0))
                builder.BreakLine2Anchor = part.Points.CreatePoint(New Point3d(second(0), second(1), 0))
                builder.BreakLine1ModelAnchor = part.Points.CreatePoint(New Point3d(0, 0, a))
                builder.BreakLine2ModelAnchor = part.Points.CreatePoint(New Point3d(0, 0, b))
                builder.Gap.RightHandSide = cut.GetAttribute("gap")
                builder.Commit()
            Finally
                builder.Destroy()
            End Try
            uf.Draw.UpdateOneView(sheet.Tag, view.Tag)
            recorded.Add(FormatNumber(a) & "," & FormatNumber(b))
        Next

        Dim axial As Double() = ReadValues(entry, "axial_bounds")
        Dim pieces As DraftingView() = BrokenPieces(uf, view)
        If pieces.Length <> cuts.Count + 1 Then Throw New InvalidOperationException("NX did not keep all planned shaft view pieces")
        Dim left As Double() = AxialProjection(uf, pieces(0), axial(0))
        Dim right As Double() = AxialProjection(uf, pieces(pieces.Length - 1), axial(1))
        Dim wanted As Double() = ReadValues(entry, "origin")
        Dim actual As Double() = {(left(0) + right(0)) / 2, (left(1) + right(1)) / 2}
        Dim placement As Point3d = view.GetDrawingReferencePoint()
        view.MoveView(New Point3d(placement.X + wanted(0) - actual(0), placement.Y + wanted(1) - actual(1), placement.Z))
        uf.Draw.UpdateOneView(sheet.Tag, view.Tag)
        part.SetUserAttribute(ShaftDrawingBreaks, -1, String.Join(" ", recorded), Update.Option.Later)
    End Sub

    Private Sub OrientShaftView(uf As UFSession, sheet As DraftingDrawingSheet, view As Tag)
        uf.Draw.SetViewAngle(view, 90.0)
        uf.Draw.UpdateOneView(sheet.Tag, view)
        Dim origin As Double() = Project(uf, view, New Double() {0, 0, 0})
        Dim endAxial As Double() = Project(uf, view, New Double() {0, 0, 1})
        If endAxial(0) < origin(0) Then
            uf.Draw.SetViewAngle(view, 270.0)
            uf.Draw.UpdateOneView(sheet.Tag, view)
        End If
    End Sub

    Private Sub CheckViewFrame(uf As UFSession, sheet As DraftingDrawingSheet, view As Tag, entry As XmlElement, midpoint As Double())
        Dim target As Double() = ReadValues(entry, "origin")
        Dim center As Double() = Project(uf, view, midpoint)
        If Math.Abs(center(0) - target(0)) > 0.01 OrElse Math.Abs(center(1) - target(1)) > 0.01 Then
            Dim current(1) As Double
            uf.Draw.AskDrawingRefPt(view, current)
            uf.Draw.SetDrawingRefPt(sheet.Tag, view, New Double() {current(0) + target(0) - center(0), current(1) + target(1) - center(1)})
            center = Project(uf, view, midpoint)
        End If
        If Math.Abs(center(0) - target(0)) > 0.05 OrElse Math.Abs(center(1) - target(1)) > 0.05 Then
            Throw New InvalidOperationException("NX could not place the " & entry.GetAttribute("kind") & " view at its planned center")
        End If
        Dim axes As String() = entry.GetAttribute("axes").Split(New Char() {" "c}, StringSplitOptions.RemoveEmptyEntries)
        Dim scale As Double = Number(entry, "scale")
        For axis As Integer = 0 To axes.Length - 1
            Dim point As Double() = DirectCast(midpoint.Clone(), Double())
            Dim modelAxis As Integer = "xyz".IndexOf(axes(axis)(axes(axis).Length - 1))
            point(modelAxis) += If(axes(axis).StartsWith("-", StringComparison.Ordinal), -1.0, 1.0)
            Dim projected As Double() = Project(uf, view, point)
            If Math.Abs(projected(axis) - center(axis) - scale) > 0.0001 OrElse
                    Math.Abs(projected(1 - axis) - center(1 - axis)) > 0.0001 Then
                Throw New InvalidOperationException("NX modeling view axes differ from the planned " & entry.GetAttribute("kind") & " projection")
            End If
        Next
    End Sub

    Private Function Project(uf As UFSession, view As Tag, point As Double()) As Double()
        Dim projected(1) As Double
        uf.View.MapModelToDrawing(view, point, projected)
        Return projected
    End Function

    Private Class DraftAnchor
        Public ReadOnly Point As Double()
        Public ReadOnly Association As UFDrf.[Object]
        Public ReadOnly ModelPoint As Double()
        Public ReadOnly SectionEdge As Boolean

        Public Sub New(position As Double(), associationIn As UFDrf.[Object], modelPosition As Double(), Optional cutEdge As Boolean = False)
            Point = position
            Association = associationIn
            ModelPoint = modelPosition
            SectionEdge = cutEdge
        End Sub
    End Class

    Private Function SectionEdgeCurve(uf As UFSession, tag As Tag) As Tag
        Dim kind, subtype As Integer
        uf.Obj.AskTypeAndSubtype(tag, kind, subtype)
        If kind = UFConstants.UF_section_edge_type Then
            Dim curve As Tag = Tag.Null
            uf.Draw.AskCurveOfSxedge(tag, curve)
            Return curve
        End If
        If TypeOf NXObjectManager.Get(tag) Is DraftingCurve Then
            Dim role As UFDraw.DraftingCurveType
            uf.Draw.AskDraftingCurveType(tag, role)
            If role = UFDraw.DraftingCurveType.SectionEdgeType Then Return tag
        End If
        Return Tag.Null
    End Function

    Private Function DrawingAnchors(uf As UFSession, view As DraftingView, Optional section As Boolean = False) As List(Of DraftAnchor)
        Dim points As New List(Of DraftAnchor)()
        Dim curveCount As Integer
        Dim displayed As Tag() = Nothing
        uf.Draw.AskDisplayedObjects(view.Tag, curveCount, displayed)
        For i As Integer = 0 To curveCount - 1
            Dim tag As Tag = displayed(i)
            Dim cut As Tag = If(section, SectionEdgeCurve(uf, tag), Tag.Null)
            Dim curve As TaggedObject = NXObjectManager.Get(If(cut = Tag.Null, tag, cut))
            If Not (TypeOf curve Is DraftingCurve OrElse TypeOf curve Is Edge OrElse TypeOf curve Is Line OrElse TypeOf curve Is Arc) Then Continue For
            If section AndAlso IsSectionHatch(uf, tag) Then Continue For
            Dim evaluator As IntPtr = IntPtr.Zero
            uf.Eval.Initialize(curve.Tag, evaluator)
            Try
                Dim isLine, isArc As Boolean
                uf.Eval.IsLine(evaluator, isLine)
                uf.Eval.IsArc(evaluator, isArc)
                If isLine Then
                    Dim limits(1) As Double
                    uf.Eval.AskLimits(evaluator, limits)
                    For endpoint As Integer = 0 To 1
                        Dim point(2), derivatives(2) As Double
                        uf.Eval.Evaluate(evaluator, 0, limits(endpoint), point, derivatives)
                        points.Add(New DraftAnchor(Project(uf, view.Tag, point),
                            DraftAssociation(uf, view.Tag, tag, UFDrf.AssocType.EndPoint, endpoint + 1), point, cut <> Tag.Null))
                    Next
                ElseIf isArc Then
                    Dim properties As UFEval.Arc
                    uf.Eval.AskArc(evaluator, properties)
                    Dim limits(1), point(2), derivatives(2) As Double
                    uf.Eval.AskLimits(evaluator, limits)
                    uf.Eval.Evaluate(evaluator, 0, (limits(0) + limits(1)) / 2, point, derivatives)
                    points.Add(New DraftAnchor(Project(uf, view.Tag, properties.center),
                        DraftAssociation(uf, view.Tag, curve.Tag, UFDrf.AssocType.ArcCenter, 0), point))
                End If
            Finally
                uf.Eval.Free(evaluator)
            End Try
        Next
        Return points
    End Function

    Private Function DraftAssociation(uf As UFSession, view As Tag, curve As Tag, association As UFDrf.AssocType, modifier As Integer) As UFDrf.[Object]
        Dim result As UFDrf.[Object]
        uf.Drf.InitObjectStructure(result)
        result.object_tag = curve
        result.object_view_tag = view
        result.object_assoc_type = association
        result.object_assoc_modifier = modifier
        Return result
    End Function

    Private Function PickAnchor(points As List(Of DraftAnchor), target As Double(), arc As Boolean, axis As Integer, reference As String,
                                Optional sectionEdge As Boolean = False) As UFDrf.[Object]
        Dim best As DraftAnchor = Nothing
        Dim score As Double = Double.PositiveInfinity
        For Each candidate As DraftAnchor In points
            If sectionEdge AndAlso Not candidate.SectionEdge Then Continue For
            If (candidate.Association.object_assoc_type = UFDrf.AssocType.ArcCenter) <> arc Then Continue For
            Dim x As Double = candidate.Point(0) - target(0)
            Dim y As Double = candidate.Point(1) - target(1)
            Dim gap As Double = If(axis < 0, Math.Sqrt(x*x + y*y), Math.Abs(If(axis = 0, x, y)))
            If gap > 0.08 Then Continue For
            Dim distance As Double = x*x + y*y
            If distance < score Then
                best = candidate
                score = distance
            End If
        Next
        If best Is Nothing Then Throw New InvalidOperationException("NX found no projected curve to attach " & reference)
        Return best.Association
    End Function

    Private Function AddDrawingDimension(uf As UFSession, entry As XmlElement, points As List(Of DraftAnchor), origins As Dictionary(Of String, Tag)) As Dimension
        Dim reference As String = entry.GetAttribute("ref")
        Dim view As String = entry.GetAttribute("view")
        Dim kind As String = entry.GetAttribute("kind")
        Dim axis As Integer = If(entry.GetAttribute("axis") = "h", 0, 1)
        Dim paper As Double() = DrawingPoint(entry)
        Dim label As New UFDrf.Text With {.lines_app_text = 0}
        Dim dimTag As Tag = Tag.Null
        Dim shaftDiameter As Boolean = entry.GetAttribute("shaft_diameter") = "true"
        Select Case If(shaftDiameter, "linear", kind)
            Case "linear"
                Dim arc As Boolean = entry.GetAttribute("pitch") = "true"
                Dim bore As Boolean = entry.GetAttribute("section_edge") = "true"
                Dim first As UFDrf.[Object] = PickAnchor(points, ReadValues(entry, "first"), arc, If(arc, -1, axis), reference, bore)
                Dim second As UFDrf.[Object] = PickAnchor(points, ReadValues(entry, "second"), arc, If(arc, -1, axis), reference, bore)
                If axis = 0 Then
                    uf.Drf.CreateHorizontalDim(first, second, label, paper, dimTag)
                Else
                    uf.Drf.CreateVerticalDim(first, second, label, paper, dimTag)
                End If
            Case "ordinate"
                Dim key As String = view & ":" & entry.GetAttribute("datum")
                Dim origin As Tag = Tag.Null
                If Not origins.TryGetValue(key, origin) Then
                    Dim datum As UFDrf.[Object] = PickAnchor(points, ReadValues(entry, "datum"), False, -1, reference)
                    uf.Drf.CreateOrdorigin(datum, 1, 1, 2, "CADMCP_DATUM", origin)
                    origins.Add(key, origin)
                End If
                Dim item As UFDrf.[Object] = PickAnchor(points, ReadValues(entry, "point"), entry.GetAttribute("arc") = "true", -1, reference)
                uf.Drf.CreateOrddimension(origin, axis + 1, item, 0.0, 0.0, label, 1, paper, dimTag)
            Case "diameter"
                Dim arc As UFDrf.[Object] = PickAnchor(points, ReadValues(entry, "point"), True, -1, reference)
                uf.Drf.CreateDiameterDim(arc, label, paper, dimTag)
            Case Else
                Throw New InvalidOperationException("Unsupported NX dimension: " & kind)
        End Select
        Dim dimension As Dimension = DirectCast(NXObjectManager.Get(dimTag), Dimension)
        dimension.SetUserAttribute(DrawingRef, -1, reference, Update.Option.Later)
        dimension.SetUserAttribute(DrawingKind, -1, If(shaftDiameter, "shaft_diameter", kind), Update.Option.Later)
        dimension.SetUserAttribute(DrawingView, -1, view, Update.Option.Later)
        If entry.HasAttribute("plate_ordinate") Then
            dimension.SetUserAttribute(DrawingPlateOrdinate, -1, entry.GetAttribute("plate_ordinate"), Update.Option.Later)
        End If
        If shaftDiameter Then ApplyShaftFit(dimension, TryCast(entry.SelectSingleNode("fit"), XmlElement))
        If entry.HasAttribute("prefix") OrElse entry.HasAttribute("suffix") Then
            Using suffix As AppendedText = dimension.GetAppendedText()
                Dim prefix As String = entry.GetAttribute("prefix")
                If prefix <> "" Then suffix.SetBeforeText(New String() {prefix})
                If entry.HasAttribute("suffix") Then suffix.SetAfterText(New String() {entry.GetAttribute("suffix")})
                dimension.SetAppendedText(suffix)
            End Using
        End If
        Return dimension
    End Function

    Private Sub ApplyShaftFit(dimension As Dimension, fit As XmlElement)
        If fit Is Nothing OrElse fit.GetAttribute("mode") = "code" Then
            dimension.ToleranceType = ToleranceType.None
            Return
        End If
        If fit.GetAttribute("mode") <> "deviations" Then Throw New InvalidOperationException("Invalid NX shaft fit display mode")
        dimension.ToleranceType = ToleranceType.BilateralTwoLines
        dimension.UpperToleranceValue = Number(fit, "upper_mm")
        dimension.LowerToleranceValue = Number(fit, "lower_mm")
        dimension.ToleranceDecimalPlaces = Integer.Parse(fit.GetAttribute("decimals"), Culture)
    End Sub

    Private Sub UpdateShaftFits(active As Session, part As Part, request As XmlElement)
        Dim updates As XmlNodeList = request.SelectNodes("update_fit")
        If updates.Count = 0 Then Return
        Dim dimensions As New Dictionary(Of String, Dimension)(StringComparer.Ordinal)
        For Each dimension As Dimension In part.Dimensions
            If AttributeText(dimension, DrawingKind) = "shaft_diameter" Then dimensions.Add(AttributeText(dimension, DrawingRef), dimension)
        Next
        For Each fit As XmlElement In updates
            Dim reference As String = fit.GetAttribute("ref")
            Dim dimension As Dimension = Nothing
            If Not dimensions.TryGetValue(reference, dimension) OrElse Math.Abs(dimension.ComputedSize - Number(fit, "nominal")) > 0.002 Then
                Throw New InvalidOperationException("The NX shaft model changed before updating fit " & reference)
            End If
            ApplyShaftFit(dimension, fit)
        Next
        UpdatePart(active)
    End Sub

    Private Function ArcCenter(uf As UFSession, edge As Tag) As Double()
        Dim evaluator As IntPtr = IntPtr.Zero
        uf.Eval.Initialize(edge, evaluator)
        Try
            Dim circular As Boolean
            uf.Eval.IsArc(evaluator, circular)
            If Not circular Then Return Nothing
            Dim arc As UFEval.Arc
            uf.Eval.AskArc(evaluator, arc)
            Return arc.center
        Finally
            uf.Eval.Free(evaluator)
        End Try
    End Function

    Private Sub AddShaftCenterline(uf As UFSession, part As Part, master As Component, view As DraftingView, entry As XmlElement)
        Dim axial As Double() = ReadValues(entry, "axial_bounds")
        Dim rims As Tag() = {Tag.Null, Tag.Null}
        Dim bodies As List(Of Tag) = BodyOccurrences(master)
        If bodies.Count <> 1 Then Throw New InvalidOperationException("The NX shaft view needs one solid occurrence")
        Dim body As Body = DirectCast(NXObjectManager.Get(bodies(0)), Body)
        For Each edge As Edge In body.GetEdges()
            Dim point As Double() = ArcCenter(uf, edge.Tag)
            If point Is Nothing OrElse Math.Abs(point(0)) > 0.00001 OrElse Math.Abs(point(1)) > 0.00001 Then Continue For
            For index As Integer = 0 To axial.Length - 1
                If rims(index) = Tag.Null AndAlso Math.Abs(point(2) - axial(index)) < 0.002 Then rims(index) = edge.Tag
            Next
        Next
        If rims(0) = Tag.Null OrElse rims(1) = Tag.Null Then
            Throw New InvalidOperationException("NX found no model rims for the shaft centerline")
        End If
        Dim anchors As UFDrf.[Object]() = {DraftAssociation(uf, view.Tag, rims(0), UFDrf.AssocType.ArcCenter, 0),
                                           DraftAssociation(uf, view.Tag, rims(1), UFDrf.AssocType.ArcCenter, 0)}
        Dim tag As Tag = Tag.Null
        uf.Drf.CreateLinearCline(anchors.Length, anchors, tag)
        Dim centerline As Centerline2d = DirectCast(NXObjectManager.Get(tag), Centerline2d)
        Dim builder As Centerline2dBuilder = part.Annotations.Centerlines.CreateCenterline2dBuilder(centerline)
        Try
            builder.Settings.Extension = Number(entry, "extension")
            centerline = DirectCast(builder.Commit(), Centerline2d)
        Finally
            builder.Destroy()
        End Try
        centerline.SetUserAttribute(DrawingRef, -1, entry.GetAttribute("name"), Update.Option.Later)
        centerline.SetUserAttribute(DrawingView, -1, entry.GetAttribute("view"), Update.Option.Later)
    End Sub

    Private Sub UpdateDrawing(active As Session, uf As UFSession, part As Part)
        For Each sheet As DraftingDrawingSheet In part.DraftingDrawingSheets.ToArray()
            sheet.Open()
            For Each view As DraftingView In DrawingViews(uf, sheet)
                uf.Draw.UpdateOneView(sheet.Tag, view.Tag)
            Next
        Next
        UpdatePart(active)
        uf.Plist.UpdateAllPlists()
    End Sub

    Private Sub RevisePlateDrawing(active As Session, uf As UFSession, part As Part, request As XmlElement)
        Dim root As Component = part.ComponentAssembly.RootComponent
        If root Is Nothing OrElse root.GetChildren().Length <> 1 OrElse
                Not SamePath(PrototypePath(root.GetChildren()(0)), request.GetAttribute("master")) Then
            Throw New InvalidOperationException("NX plate drawing resolved a different model")
        End If
        Dim sheets As DraftingDrawingSheet() = part.DraftingDrawingSheets.ToArray()
        If sheets.Length <> 1 Then Throw New InvalidOperationException("NX plate revision needs one existing drawing sheet")
        UpdateDrawing(active, uf, part)
        Dim views As New Dictionary(Of String, DraftingView)(StringComparer.Ordinal)
        For Each view As DraftingView In DrawingViews(uf, sheets(0))
            views.Add(AttributeText(view, DrawingView), view)
        Next
        Dim byView As New Dictionary(Of String, OrdinateOriginDimension)(StringComparer.Ordinal)
        Dim old As New List(Of OrdinateDimension)()
        For Each dimension As Dimension In part.Dimensions
            If AttributeText(dimension, DrawingPlateOrdinate) = "" Then Continue For
            Dim ordinate As OrdinateDimension = TryCast(dimension, OrdinateDimension)
            Dim view As String = AttributeText(dimension, DrawingView)
            Dim origin As OrdinateOriginDimension = If(ordinate Is Nothing, Nothing, ordinate.GetOrdinateOrigin())
            Dim original As OrdinateOriginDimension = Nothing
            If origin Is Nothing OrElse Not views.ContainsKey(view) OrElse
                    (byView.TryGetValue(view, original) AndAlso original.Tag <> origin.Tag) Then
                Throw New InvalidOperationException("NX plate ordinates have no unique native origin in " & view)
            End If
            byView(view) = origin
            old.Add(ordinate)
        Next
        Dim origins As New Dictionary(Of String, Tag)(StringComparer.Ordinal)
        Dim kept As New HashSet(Of Tag)()
        Dim added As New List(Of XmlElement)()
        For Each entry As XmlElement In request.SelectNodes("dimension")
            Dim view As String = entry.GetAttribute("view")
            Dim binding As String = entry.GetAttribute("plate_ordinate")
            If binding = "" OrElse Not byView.ContainsKey(view) Then
                Throw New InvalidOperationException("NX plate revision has no managed ordinate origin for " & view)
            End If
            origins(view & ":" & entry.GetAttribute("datum")) = byView(view).Tag
            Dim nominal As Double = Number(entry, "nominal")
            Dim match As OrdinateDimension = Nothing
            For Each candidate As OrdinateDimension In old
                If kept.Contains(candidate.Tag) OrElse AttributeText(candidate, DrawingView) <> view OrElse
                        candidate.IsRetained OrElse candidate.IsOutOfDate OrElse candidate.NumberOfAssociativities < 1 OrElse
                        Math.Abs(candidate.ComputedSize - nominal) > 0.002 Then Continue For
                Dim previous As String = AttributeText(candidate, DrawingPlateOrdinate)
                If Not ShareOrdinateHoles(previous, binding) Then Continue For
                match = candidate
                If previous = binding Then Exit For
            Next
            If match Is Nothing Then
                added.Add(entry)
            Else
                kept.Add(match.Tag)
                match.SetUserAttribute(DrawingRef, -1, entry.GetAttribute("ref"), Update.Option.Later)
                match.SetUserAttribute(DrawingPlateOrdinate, -1, binding, Update.Option.Later)
            End If
        Next
        For Each dimension As OrdinateDimension In old
            If Not kept.Contains(dimension.Tag) AndAlso active.UpdateManager.AddToDeleteList(dimension) <> 0 Then
                Throw New InvalidOperationException("NX could not remove a superseded hole ordinate")
            End If
        Next
        UpdatePart(active)
        Dim anchors As New Dictionary(Of String, List(Of DraftAnchor))(StringComparer.Ordinal)
        For Each entry As XmlElement In added
            Dim view As String = entry.GetAttribute("view")
            If Not anchors.ContainsKey(view) Then anchors.Add(view, DrawingAnchors(uf, views(view)))
            Dim planned As Double() = ReadValues(entry, "point")
            Dim projected As Double() = Project(uf, views(view).Tag, ReadValues(entry, "model_point"))
            Dim paper As Double() = ReadValues(entry, "origin")
            entry.SetAttribute("point", Values(projected))
            entry.SetAttribute("origin", Values(New Double() {paper(0) + projected(0) - planned(0), paper(1) + projected(1) - planned(1)}))
            AddDrawingDimension(uf, entry, anchors(view), origins)
        Next
        UpdatePart(active)
    End Sub

    Private Function ShareOrdinateHoles(first As String, second As String) As Boolean
        Dim a As String() = first.Split(" "c)
        Dim b As String() = second.Split(" "c)
        If a.Length < 3 OrElse b.Length < 3 OrElse a(0) <> b(0) OrElse a(1) <> b(1) Then Return False
        For i As Integer = 2 To a.Length - 1
            If Array.IndexOf(b, a(i), 2) >= 2 Then Return True
        Next
        Return False
    End Function

    Private Function RevisionSection(part As Part) As TableSection
        Dim owned As TableSection = Nothing
        For Each section As TableSection In part.Annotations.TableSections.ToArray()
            If AttributeText(section, DrawingKind) <> "revision_table" Then Continue For
            If owned IsNot Nothing Then Throw New InvalidOperationException("NX has multiple managed revision tables")
            owned = section
        Next
        Return owned
    End Function

    Private Sub WriteRevisionTable(uf As UFSession, part As Part, entry As XmlElement)
        Dim section As TableSection = RevisionSection(part)
        Dim table As Tag = Tag.Null
        Dim definitions As XmlNodeList = entry.SelectNodes("column")
        If section Is Nothing Then
            Dim prefs As UFTabnot.SectionPrefs
            uf.Tabnot.AskDefaultSectionPrefs(prefs)
            prefs.attach_point = UFTabnot.AttachPoint.AttachPointBottomLeft
            prefs.header_location = UFTabnot.HeaderLocation.HeaderLocationAbove
            uf.Tabnot.Create(prefs, DrawingPoint(entry), table)
            Dim oldColumns As Tag() = TableColumns(uf, table)
            Dim index As Integer = 0
            For Each definition As XmlElement In definitions
                Dim column As Tag = Tag.Null
                uf.Tabnot.CreateColumn(Number(definition, "width"), column)
                uf.Tabnot.AddColumn(table, column, index)
                index += 1
            Next
            For Each column As Tag In oldColumns
                uf.Tabnot.RemoveColumn(column)
            Next
        Else
            uf.Tabnot.AskTabularNoteOfSection(section.Tag, table)
        End If
        Dim columns As Tag() = TableColumns(uf, table)
        If columns.Length <> definitions.Count Then Throw New InvalidOperationException("NX revision table has unexpected columns")

        Dim headerCount As Integer
        uf.Tabnot.AskNmHeaderRows(table, headerCount)
        Dim header As Tag = Tag.Null
        If headerCount = 0 Then
            uf.Tabnot.CreateRow(7.0, header)
            uf.Tabnot.AddHeaderRow(table, header, 0)
        ElseIf headerCount = 1 Then
            uf.Tabnot.AskNthHeaderRow(table, 0, header)
        Else
            Throw New InvalidOperationException("NX revision table has multiple headers")
        End If
        For index As Integer = 0 To columns.Length - 1
            Dim definition As XmlElement = DirectCast(definitions.Item(index), XmlElement)
            SetRevisionCell(uf, TableCell(uf, header, columns(index)), definition.GetAttribute("label"))
        Next

        Dim entries As XmlNodeList = entry.SelectNodes("row")
        Dim rowCount As Integer
        uf.Tabnot.AskNmRows(table, rowCount)
        For index As Integer = rowCount - 1 To entries.Count Step -1
            Dim row As Tag = Tag.Null
            uf.Tabnot.AskNthRow(table, index, row)
            uf.Tabnot.RemoveRow(row)
        Next
        For index As Integer = 0 To entries.Count - 1
            Dim row As Tag = Tag.Null
            If index < rowCount Then
                uf.Tabnot.AskNthRow(table, index, row)
            Else
                uf.Tabnot.CreateRow(7.0, row)
                uf.Tabnot.AddRow(table, row, index)
            End If
            uf.Tabnot.SetRowHeight(row, 7.0)
            Dim cells As XmlNodeList = entries.Item(index).SelectNodes("cell")
            If cells.Count <> columns.Length Then Throw New InvalidOperationException("NX revision row has unexpected cells")
            For column As Integer = 0 To columns.Length - 1
                SetRevisionCell(uf, TableCell(uf, row, columns(column)), cells.Item(column).InnerText)
            Next
        Next
        uf.Tabnot.Update(table)
        Dim sectionCount As Integer
        uf.Tabnot.AskNmSections(table, sectionCount)
        If sectionCount <> 1 Then Throw New InvalidOperationException("NX did not create one visible revision table section")
        If section Is Nothing Then
            Dim sectionTag As Tag = Tag.Null
            uf.Tabnot.AskNthSection(table, 0, sectionTag)
            section = DirectCast(NXObjectManager.Get(sectionTag), TableSection)
            section.SetUserAttribute(DrawingKind, -1, "revision_table", Update.Option.Later)
        End If
    End Sub

    Private Sub SetRevisionCell(uf As UFSession, cell As Tag, text As String)
        Dim prefs As UFTabnot.CellPrefs
        uf.Tabnot.AskCellPrefs(cell, prefs)
        prefs.format = UFTabnot.Format.FormatText
        prefs.is_a_formula = False
        prefs.is_protected = False
        uf.Tabnot.SetCellPrefs(cell, prefs)
        uf.Tabnot.SetCellText(cell, text)
    End Sub

    Private Sub ReportRevisionTable(uf As UFSession, part As Part, result As XmlElement)
        Dim section As TableSection = RevisionSection(part)
        For Each other As TableSection In part.Annotations.TableSections.ToArray()
            If section IsNot Nothing AndAlso other.Tag = section.Tag Then Continue For
            ReportAnnotation(other, Child(result, "native_table"))
        Next
        If section Is Nothing Then Return
        Dim data As XmlElement = Child(result, "revision_table")
        ReportAnnotation(section, data)
        Dim table As Tag = Tag.Null
        uf.Tabnot.AskTabularNoteOfSection(section.Tag, table)
        Dim columns As Tag() = TableColumns(uf, table)
        Dim rowCount, headerCount As Integer
        uf.Tabnot.AskNmRows(table, rowCount)
        uf.Tabnot.AskNmHeaderRows(table, headerCount)
        If headerCount <> 1 Then Throw New InvalidOperationException("NX native revision table lost its header")
        Dim header As Tag = Tag.Null
        uf.Tabnot.AskNthHeaderRow(table, 0, header)
        ReportRevisionCells(uf, header, columns, Child(data, "header"))
        For index As Integer = 0 To rowCount - 1
            Dim row As Tag = Tag.Null
            uf.Tabnot.AskNthRow(table, index, row)
            ReportRevisionCells(uf, row, columns, Child(data, "row"))
        Next
    End Sub

    Private Sub ReportRevisionCells(uf As UFSession, row As Tag, columns As Tag(), data As XmlElement)
        For Each column As Tag In columns
            Dim cell As Tag = TableCell(uf, row, column)
            Dim raw As String = Nothing
            Dim displayed As String = Nothing
            uf.Tabnot.AskCellText(cell, raw)
            uf.Tabnot.AskEvaluatedCellText(cell, displayed)
            Dim entry As XmlElement = Child(data, "cell")
            Dim prefs As UFTabnot.CellPrefs
            uf.Tabnot.AskCellPrefs(cell, prefs)
            entry.SetAttribute("editable", If(prefs.is_protected, "false", "true"))
            Child(entry, "raw").InnerText = If(raw, "").Replace(vbCrLf, vbLf)
            Child(entry, "displayed").InnerText = If(displayed, "").Replace(vbCrLf, vbLf)
        Next
    End Sub

    Private Sub BuildPartsList(uf As UFSession, master As Component, entry As XmlElement)
        Dim prefs As UFPlist.Prefs
        uf.Plist.AskDefaultPrefs(prefs)
        prefs.allowManualRows = False
        prefs.auto_update = True
        prefs.create_new_rows_as_locked = False
        prefs.sort_on_update = False
        prefs.highlight_manual_text = False
        prefs.initial_callout_field = "1"
        prefs.callout_increment = 1
        prefs.grow_direction = CType(PlistGrowUp, UFPlist.GrowDirection)
        prefs.section_prefs.attach_point = UFTabnot.AttachPoint.AttachPointBottomLeft
        prefs.section_prefs.header_location = UFTabnot.HeaderLocation.HeaderLocationBelow
        Dim table As Tag = Tag.Null
        uf.Plist.Create(prefs, DrawingPoint(entry), table)

        Dim oldColumns As Tag() = TableColumns(uf, table)
        Dim kinds As UFPlist.ColumnType() = {UFPlist.ColumnType.ColumnTypeCallout, UFPlist.ColumnType.ColumnTypeGeneral,
            UFPlist.ColumnType.ColumnTypeGeneral, UFPlist.ColumnType.ColumnTypeQuantity, UFPlist.ColumnType.ColumnTypeGeneral}
        Dim formulas As String() = {"<W$=@CALLOUT>", "<W$=@PartNo>", "<W$=@Title>", "$~Q", "<W$=@CADMCP_Material>"}
        Dim columns As New List(Of Tag)()
        For Each node As XmlElement In entry.SelectNodes("column")
            Dim settings As UFPlist.ColPrefs
            uf.Plist.AskDefaultColPrefs(settings)
            settings.default_string = formulas(columns.Count)
            settings.is_key_field = columns.Count = 1
            settings.is_protected = False
            Dim column As Tag = Tag.Null
            uf.Plist.CreateColumn(Number(node, "width"), settings, kinds(columns.Count), column)
            uf.Tabnot.AddColumn(table, column, columns.Count)
            columns.Add(column)
        Next
        For Each column As Tag In oldColumns
            uf.Tabnot.RemoveColumn(column)
        Next

        Dim headerCount As Integer
        uf.Tabnot.AskNmHeaderRows(table, headerCount)
        Dim header As Tag = Tag.Null
        If headerCount = 0 Then
            uf.Tabnot.CreateRow(7.0, header)
            uf.Tabnot.AddHeaderRow(table, header, 0)
        Else
            uf.Tabnot.AskNthHeaderRow(table, 0, header)
            uf.Tabnot.SetRowHeight(header, 7.0)
        End If
        For i As Integer = headerCount - 1 To 1 Step -1
            Dim extra As Tag = Tag.Null
            uf.Tabnot.AskNthHeaderRow(table, i, extra)
            uf.Tabnot.RemoveRow(extra)
        Next
        Dim index As Integer = 0
        For Each node As XmlElement In entry.SelectNodes("column")
            uf.Tabnot.SetCellText(TableCell(uf, header, columns(index)), node.GetAttribute("label"))
            index += 1
        Next

        Dim components As New Dictionary(Of String, Component)(StringComparer.Ordinal)
        For Each item As Component In master.GetChildren()
            components.Add(InstanceName(item), item)
        Next
        Dim included As New List(Of Tag)()
        Dim items As New Dictionary(Of String, String)(StringComparer.Ordinal)
        For Each row As XmlElement In entry.SelectNodes("row")
            Dim partNo As String = row.GetAttribute("part_no")
            items.Add(partNo, row.GetAttribute("item"))
            For Each node As XmlElement In row.SelectNodes("component")
                Dim item As Component = components(node.GetAttribute("instance"))
                If AttributeText(TryCast(item.Prototype, NXObject), "PartNo") <> partNo Then
                    Throw New InvalidOperationException("NX parts list resolved an unexpected prototype for " & InstanceName(item))
                End If
                included.Add(item.Tag)
            Next
        Next
        Dim current As HashSet(Of Tag) = PartsListObjects(uf, table)
        For Each item As Tag In current
            If Not included.Contains(item) Then uf.Plist.RemoveObject(table, True, item)
        Next
        For Each item As Tag In included
            If Not current.Contains(item) Then uf.Plist.AddObject(table, True, item)
        Next
        uf.Plist.Update(table)
        Dim rowCount As Integer
        uf.Tabnot.AskNmRows(table, rowCount)
        For i As Integer = 0 To rowCount - 1
            Dim row As Tag = Tag.Null
            uf.Tabnot.AskNthRow(table, i, row)
            uf.Tabnot.SetRowHeight(row, 7.0)
            Dim partNo As String = TableText(uf, row, columns(1))
            If Not items.ContainsKey(partNo) Then Continue For
            If TableText(uf, row, columns(0)) <> items(partNo) Then
                uf.Tabnot.SetCellText(TableCell(uf, row, columns(0)), items(partNo))
            End If
        Next
        uf.Tabnot.Update(table)
    End Sub

    Private Function PartsListObjects(uf As UFSession, table As Tag) As HashSet(Of Tag)
        Dim count As Integer
        Dim tags As Tag() = Nothing
        uf.Plist.AskObjects(table, count, tags)
        Return New HashSet(Of Tag)(If(tags, Array.Empty(Of Tag)()))
    End Function

    Private Function TableColumns(uf As UFSession, table As Tag) As Tag()
        Dim count As Integer
        uf.Tabnot.AskNmColumns(table, count)
        Dim columns(count - 1) As Tag
        For i As Integer = 0 To count - 1
            uf.Tabnot.AskNthColumn(table, i, columns(i))
        Next
        Return columns
    End Function

    Private Function TableCell(uf As UFSession, row As Tag, column As Tag) As Tag
        Dim cell As Tag = Tag.Null
        uf.Tabnot.AskCellAtRowCol(row, column, cell)
        Return cell
    End Function

    Private Function TableText(uf As UFSession, row As Tag, column As Tag) As String
        Dim value As String = Nothing
        uf.Tabnot.AskEvaluatedCellText(TableCell(uf, row, column), value)
        Return If(value, "").Trim()
    End Function

    Private Sub ReportPartsLists(uf As UFSession, master As Component, result As XmlElement)
        Dim count As Integer
        Dim tables As Tag() = Nothing
        uf.Plist.AskTags(tables, count)
        For i As Integer = 0 To count - 1
            Dim table As Tag = tables(i)
            Dim list As XmlElement = Child(result, "bom")
            Dim components As New HashSet(Of Tag)()
            Dim quantities As New Dictionary(Of String, Integer)(StringComparer.Ordinal)
            For Each item As Component In master.GetChildren()
                components.Add(item.Tag)
                Dim code As String = AttributeText(TryCast(item.Prototype, NXObject), "PartNo")
                Dim quantity As Integer
                quantities.TryGetValue(code, quantity)
                quantities(code) = quantity + 1
            Next
            Dim linked As Boolean = components.Count > 0 AndAlso PartsListObjects(uf, table).SetEquals(components)
            Dim columns As Tag() = TableColumns(uf, table)
            Dim rowCount As Integer
            uf.Tabnot.AskNmRows(table, rowCount)
            If columns.Length <> 5 OrElse rowCount <> quantities.Count Then linked = False
            If columns.Length = 5 Then
                For j As Integer = 0 To rowCount - 1
                    Dim row As Tag = Tag.Null
                    uf.Tabnot.AskNthRow(table, j, row)
                    Dim item As String = TableText(uf, row, columns(0))
                    Dim code As String = TableText(uf, row, columns(1))
                    Dim raw As String = TableText(uf, row, columns(3)).Replace(",", ".")
                    Dim quantity As Decimal
                    Dim expected As Integer
                    Dim ordinal As Integer
                    Dim valid As Boolean = Integer.TryParse(item, NumberStyles.None, Culture, ordinal) AndAlso ordinal > 0 AndAlso
                        Decimal.TryParse(raw, NumberStyles.AllowDecimalPoint, Culture, quantity) AndAlso
                        quantities.TryGetValue(code, expected) AndAlso quantity = expected
                    If Not valid Then linked = False
                    Dim data As XmlElement = Child(list, "row")
                    data.SetAttribute("item", item)
                    data.SetAttribute("part_no", code)
                    data.SetAttribute("title", TableText(uf, row, columns(2)))
                    data.SetAttribute("qty", If(valid, expected.ToString(Culture), raw))
                    data.SetAttribute("material", TableText(uf, row, columns(4)))
                Next
            End If
            list.SetAttribute("linked", If(linked, "true", "false"))
        Next
    End Sub

    Private Function LeaderOccurrence(uf As UFSession, master As Component, curveTag As Tag) As Component
        If curveTag = Tag.Null Then Return Nothing
        Dim curve As TaggedObject = NXObjectManager.Get(curveTag)
        Dim parents As Tag() = {curveTag}
        Dim count As Integer = 1
        If TypeOf curve Is DraftingCurve Then uf.Draw.AskDraftingCurveParents(curveTag, count, parents)
        Dim occurrence As Component = Nothing
        For i As Integer = 0 To count - 1
            Dim parent As NXObject = TryCast(NXObjectManager.Get(parents(i)), NXObject)
            If parent Is Nothing Then Continue For
            Dim owner As Component = parent.OwningComponent
            While owner IsNot Nothing AndAlso owner.Parent IsNot Nothing
                If owner.Parent.Tag = master.Tag Then Exit While
                owner = owner.Parent
            End While
            If owner Is Nothing OrElse owner.Parent Is Nothing OrElse owner.Parent.Tag <> master.Tag Then Continue For
            If occurrence IsNot Nothing AndAlso occurrence.Tag <> owner.Tag Then Return Nothing
            occurrence = owner
        Next
        Return occurrence
    End Function

    Private Sub AddBalloon(uf As UFSession, master As Component, entry As XmlElement, anchors As List(Of DraftAnchor))
        Dim instance As String = entry.GetAttribute("instance")
        Dim requested As Double() = ReadValues(entry, "anchor")
        Dim checked As New Dictionary(Of Tag, Component)()
        Dim best As DraftAnchor = Nothing
        Dim nearest As Double = Double.PositiveInfinity
        For Each candidate As DraftAnchor In anchors
            Dim association As UFDrf.[Object] = candidate.Association
            Dim occurrence As Component = Nothing
            If Not checked.TryGetValue(association.object_tag, occurrence) Then
                occurrence = LeaderOccurrence(uf, master, association.object_tag)
                checked.Add(association.object_tag, occurrence)
            End If
            If occurrence Is Nothing OrElse InstanceName(occurrence) <> instance Then Continue For
            Dim point As Double() = Project(uf, association.object_view_tag, candidate.ModelPoint)
            Dim distance As Double = (point(0) - requested(0)) ^ 2 + (point(1) - requested(1)) ^ 2
            If distance >= nearest Then Continue For
            nearest = distance
            best = candidate
        Next
        If best Is Nothing Then Throw New InvalidOperationException("NX found no visible leader geometry for occurrence " & instance)
        Dim symbolTag As Tag = Tag.Null
        Dim target As UFDrf.[Object] = best.Association
        Dim item As String = entry.GetAttribute("item")
        uf.Drf.CreateIdSymbol(CType(IdCircle, UFDrf.IdSymbolType), item, "", DrawingPoint(entry), CType(WithLeader, UFDrf.LeaderMode),
            CType(AttachObject, UFDrf.LeaderAttachType), target, best.ModelPoint, symbolTag)
        Dim symbol As IdSymbol = DirectCast(NXObjectManager.Get(symbolTag), IdSymbol)
        symbol.SetUserAttribute(DrawingKind, -1, "assembly_balloon", Update.Option.Later)
        symbol.SetUserAttribute(DrawingRef, -1, instance, Update.Option.Later)
        symbol.SetUserAttribute(DrawingView, -1, entry.GetAttribute("view"), Update.Option.Later)
        symbol.SetUserAttribute(BalloonItem, -1, item, Update.Option.Later)
    End Sub

    Private Sub ReportBalloons(uf As UFSession, part As Part, master As Component, result As XmlElement)
        For Each symbol As IdSymbol In part.Annotations.IdSymbols.ToArray()
            If AttributeText(symbol, DrawingKind) <> "assembly_balloon" Then Continue For
            Dim builder As IdSymbolBuilder = part.Annotations.IdSymbols.CreateIdSymbolBuilder(symbol)
            Dim item As String
            Try
                item = builder.UpperText.Trim()
            Finally
                builder.Destroy()
            End Try
            Dim count As Integer
            Dim associations As UFDrf.ObjectAssocData() = Nothing
            uf.Drf.AskAssociativityData(symbol.Tag, count, associations)
            Dim occurrence As Component = Nothing
            Dim view As String = ""
            If count = 1 Then
                occurrence = LeaderOccurrence(uf, master, associations(0).assoc_object_1)
                If associations(0).object_view <> Tag.Null Then
                    view = AttributeText(TryCast(NXObjectManager.Get(associations(0).object_view), NXObject), DrawingView)
                End If
            End If
            Dim instance As String = If(occurrence Is Nothing, "", InstanceName(occurrence))
            Dim associated As Boolean = occurrence IsNot Nothing AndAlso instance = AttributeText(symbol, DrawingRef) AndAlso
                item = AttributeText(symbol, BalloonItem) AndAlso view = AttributeText(symbol, DrawingView) AndAlso
                Not symbol.IsRetained AndAlso Not symbol.IsOutOfDate
            Dim data As XmlElement = Child(result, "balloon")
            data.SetAttribute("item", item)
            data.SetAttribute("view", view)
            data.SetAttribute("instance", instance)
            data.SetAttribute("part_no", If(occurrence Is Nothing, "", AttributeText(TryCast(occurrence.Prototype, NXObject), "PartNo")))
            data.SetAttribute("associated", If(associated, "true", "false"))
        Next
    End Sub

    Private Sub ReportDrawing(uf As UFSession, part As Part, package As String, result As XmlElement)
        Dim root As Component = part.ComponentAssembly.RootComponent
        If root Is Nothing OrElse root.GetChildren().Length <> 1 Then Throw New InvalidOperationException("NX drawing must resolve one master model")
        RequirePackage(root, package)
        result.SetAttribute("generated_by", AttributeText(part, ReleaseAttribute))
        result.SetAttribute("name", part.Leaf)
        result.SetAttribute("kind", "drawing")
        Dim master As Component = root.GetChildren()(0)
        Dim bored As Boolean = AttributeText(TryCast(master.Prototype, NXObject), ShaftHasBore) = "true"
        Dim shaft As Boolean = AttributeText(part, DrawingShaft) = "true" OrElse
            AttributeText(TryCast(master.Prototype, NXObject), PartProfile) = "shaft"
        Dim expectedLists As String = AttributeText(part, DrawingLists)
        Dim expectedBalloons As String = AttributeText(part, DrawingBalloons)
        result.SetAttribute("parts_lists_expected", If(expectedLists = "", "0", expectedLists))
        result.SetAttribute("balloons_expected", If(expectedBalloons = "", "0", expectedBalloons))
        ReportComponents(root, result)
        For Each sheet As DraftingDrawingSheet In part.DraftingDrawingSheets.ToArray()
            If bored Then sheet.Open()
            For Each view As DraftingView In DrawingViews(uf, sheet)
                Dim row As XmlElement = Child(result, "view")
                row.SetAttribute("kind", AttributeText(view, DrawingView))
                row.SetAttribute("id", view.JournalIdentifier)
                row.SetAttribute("sheet", sheet.JournalIdentifier)
            Next
        Next
        Dim plateCenters As Dictionary(Of String, Double()) = Nothing
        For Each dimension As Dimension In part.Dimensions
            ReportAnnotation(dimension, Child(result, "native_dimension"))
            Dim reference As String = AttributeText(dimension, DrawingRef)
            If reference = "" Then Continue For
            Dim kind As String = AttributeText(dimension, DrawingKind)
            Dim row As XmlElement = Child(result, "dimension")
            row.SetAttribute("ref", reference)
            row.SetAttribute("id", dimension.JournalIdentifier)
            row.SetAttribute("view", AttributeText(dimension, DrawingView))
            row.SetAttribute("kind", If(kind = "shaft_diameter", "diameter", kind))
            row.SetAttribute("value", FormatNumber(dimension.ComputedSize))
            Dim associated As Boolean = Not dimension.IsRetained AndAlso Not dimension.IsOutOfDate AndAlso
                dimension.NumberOfAssociativities >= If(kind = "linear" OrElse kind = "shaft_diameter", 2, 1)
            row.SetAttribute("associative", If(associated, "true", "false"))
            row.SetAttribute("nominal", If(NominalText(dimension), "true", "false"))
            Dim ordinate As String = AttributeText(dimension, DrawingPlateOrdinate)
            If ordinate <> "" Then
                row.SetAttribute("plate_ordinate", ordinate)
                If plateCenters Is Nothing Then plateCenters = ReadPlateCenters(uf, DirectCast(master.Prototype, Part), result.OwnerDocument)
                row.SetAttribute("plate_ordinate_valid",
                                 If(PlateOrdinateMatches(ordinate, dimension.ComputedSize, plateCenters), "true", "false"))
            End If
            If reference = "bore0_dia" Then row.SetAttribute("section_wall_heights", Values(BoreWallAssociations(uf, dimension)))
            If kind = "diameter" OrElse shaft Then
                Using suffix As AppendedText = dimension.GetAppendedText()
                    Dim prefix As String = String.Join(" ", If(suffix.GetBeforeText(), Array.Empty(Of String)())).Trim()
                    If kind = "shaft_diameter" AndAlso (prefix = ChrW(&H2300) OrElse prefix = ChrW(&HD8) OrElse prefix = ChrW(&H3A6)) Then prefix = "<O>"
                    row.SetAttribute("prefix", prefix)
                    Dim after As String = String.Join(" ", If(suffix.GetAfterText(), Array.Empty(Of String)())).Trim()
                    row.SetAttribute("suffix", after)
                    If kind = "shaft_diameter" Then ReportFit(dimension, after, row)
                End Using
            End If
        Next
        For Each note As Note In part.Notes
            Dim row As XmlElement = Child(result, "note")
            row.SetAttribute("kind", AttributeText(note, DrawingKind))
            ReportAnnotation(note, row)
            For Each line As String In note.GetText()
                Child(row, "line").InnerText = line
            Next
        Next
        ReportRevisionTable(uf, part, result)
        If shaft Then ReportShaftDrawing(uf, part, master, result)
        ReportPartsLists(uf, master, result)
        ReportBalloons(uf, part, master, result)
    End Sub

    Private Function ReadPlateCenters(uf As UFSession, part As Part, document As XmlDocument) As Dictionary(Of String, Double())
        Dim measurements As XmlElement = document.CreateElement("holes")
        For Each feature As Feature In part.Features
            Dim group As String = AttributeText(feature, HoleGroupAttribute)
            If group = "" OrElse feature.Suppressed Then Continue For
            MeasureHole(uf, feature, group, AttributeText(feature, HoleParameterAttribute), measurements)
        Next
        Dim centers As New Dictionary(Of String, Double())(StringComparer.Ordinal)
        For Each hole As XmlElement In measurements.SelectNodes("hole")
            centers.Add(hole.GetAttribute("feature"), ReadValues(hole, "center"))
        Next
        Return centers
    End Function

    Private Function PlateOrdinateMatches(binding As String, value As Double, centers As Dictionary(Of String, Double())) As Boolean
        Dim fields As String() = binding.Split(" "c)
        If fields.Length < 3 Then Return False
        Dim axis As String = fields(0)
        If axis <> "x" AndAlso axis <> "-x" AndAlso axis <> "y" AndAlso axis <> "-y" Then Return False
        Dim index As Integer = If(axis.EndsWith("x", StringComparison.Ordinal), 0, 1)
        Dim sign As Double = If(axis.StartsWith("-", StringComparison.Ordinal), -1.0, 1.0)
        Dim datum As Double = Double.Parse(fields(1), Culture)
        For i As Integer = 2 To fields.Length - 1
            Dim center As Double() = Nothing
            If Not centers.TryGetValue(fields(i), center) OrElse Math.Abs(sign * center(index) - datum - value) > 0.002 Then Return False
        Next
        Return True
    End Function

    Private Sub ReportAnnotation(annotation As Annotation, row As XmlElement)
        Dim origin As Point3d = annotation.AnnotationOrigin
        row.SetAttribute("id", annotation.JournalIdentifier)
        row.SetAttribute("origin", Values(New Double() {origin.X, origin.Y, origin.Z}))
    End Sub

    Private Sub ReportFit(dimension As Dimension, suffix As String, row As XmlElement)
        Select Case dimension.ToleranceType
            Case ToleranceType.None
                If suffix <> "" Then Child(row, "fit").SetAttribute("mode", "code")
            Case ToleranceType.BilateralTwoLines
                Dim values As XmlElement = Child(row, "fit")
                values.SetAttribute("mode", "deviations")
                values.SetAttribute("upper_mm", FormatNumber(dimension.UpperToleranceValue))
                values.SetAttribute("lower_mm", FormatNumber(dimension.LowerToleranceValue))
                values.SetAttribute("decimals", dimension.ToleranceDecimalPlaces.ToString(Culture))
            Case Else
                Child(row, "fit").SetAttribute("mode", "unplanned")
        End Select
    End Sub

    Private Sub ReportShaftDrawing(uf As UFSession, part As Part, master As Component, result As XmlElement)
        result.SetAttribute("shaft", "true")
        result.SetAttribute("shaft_dimensions", AttributeText(part, ShaftDrawingDims))
        result.SetAttribute("shaft_reference_dimensions", AttributeText(part, ShaftDrawingRefs))
        result.SetAttribute("shaft_fits", AttributeText(part, ShaftDrawingFits))
        result.SetAttribute("shaft_breaks", AttributeText(part, ShaftDrawingBreaks))
        Dim model As Part = TryCast(master.Prototype, Part)
        If AttributeText(model, PartProfile) <> "shaft" Then Throw New InvalidOperationException("NX shaft drawing lost its native shaft model")
        Dim steps As XmlElement = Child(result, "shaft_model")
        Dim bored As Boolean = AttributeText(model, ShaftHasBore) = "true"
        If bored Then steps.SetAttribute("shaft_bore", "true")
        Dim z As Double = 0.0
        For Each feature As Feature In model.Features
            If feature.Suppressed Then Continue For
            If bored AndAlso AttributeText(feature, HoleParameterAttribute) = ShaftBoreDiameter Then
                RequireExpressionLink(feature, ShaftBoreDiameter)
                MeasureHole(uf, feature, AttributeText(feature, HoleGroupAttribute), ShaftBoreDiameter, steps)
            End If
            Dim index As String = AttributeText(feature, ShaftIndex)
            If index = "" Then Continue For
            RequireExpressionLink(feature, ShaftLength & index)
            RequireExpressionLink(feature, ShaftDiameter & index)
            Dim length As Double = model.Expressions.FindObject(ShaftLength & index).Value
            Dim diameter As Double = model.Expressions.FindObject(ShaftDiameter & index).Value
            WriteShaftStep(steps, feature.Name, index, z, length, diameter)
            z += length
        Next
        For Each sheet As DraftingDrawingSheet In part.DraftingDrawingSheets.ToArray()
            For Each view As DraftingView In DrawingViews(uf, sheet)
                If AttributeText(view, DrawingView) <> "front" Then Continue For
                If view.IsBroken Then ReportBrokenShaft(uf, part, sheet, view, z, result)
                If bored Then ReportShaftSection(uf, part, view, result)
            Next
        Next

        For Each centerline As Centerline In part.Annotations.Centerlines.ToArray()
            Dim name As String = AttributeText(centerline, DrawingRef)
            If name = "" Then Continue For
            Dim row As XmlElement = Child(result, "centerline")
            row.SetAttribute("name", name)
            Dim viewName As String = AttributeText(centerline, DrawingView)
            row.SetAttribute("view", viewName)
            Dim count As Integer
            Dim associations As UFDrf.ObjectAssocData() = Nothing
            uf.Drf.AskAssociativityData(centerline.Tag, count, associations)
            Dim ends As New SortedSet(Of Double)()
            For index As Integer = 0 To count - 1
                Dim link As UFDrf.ObjectAssocData = associations(index)
                If link.object_view = Tag.Null Then Continue For
                Dim view As DraftingView = TryCast(NXObjectManager.Get(link.object_view), DraftingView)
                If view Is Nothing Then Continue For
                Dim kind As String = AttributeText(view, DrawingView)
                If kind = "" Then kind = AttributeText(view.GetBrokenViewMaster(), DrawingView)
                If kind <> viewName Then Continue For
                For Each tag As Tag In New Tag() {link.assoc_object_1, link.assoc_object_2}
                    If tag = Tag.Null Then Continue For
                    Dim tags As Tag() = {tag}
                    Dim parentCount As Integer = 1
                    If TypeOf NXObjectManager.Get(tag) Is DraftingCurve Then uf.Draw.AskDraftingCurveParents(tag, parentCount, tags)
                    For parentIndex As Integer = 0 To parentCount - 1
                        Dim edge As Edge = TryCast(NXObjectManager.Get(tags(parentIndex)), Edge)
                        If edge Is Nothing Then Continue For
                        Dim owner As Component = edge.OwningComponent
                        If If(owner Is Nothing, edge.OwningPart.Tag <> model.Tag, owner.Tag <> master.Tag) Then Continue For
                        Dim point As Double() = ArcCenter(uf, edge.Tag)
                        If point IsNot Nothing AndAlso Math.Abs(point(0)) < 0.00001 AndAlso Math.Abs(point(1)) < 0.00001 Then ends.Add(point(2))
                    Next
                Next
            Next
            Dim associated As Boolean = ends.Count = 2 AndAlso Not centerline.IsRetained AndAlso Not centerline.IsOutOfDate
            row.SetAttribute("associative", If(associated, "true", "false"))
            row.SetAttribute("axial_bounds", Values(New List(Of Double)(ends).ToArray()))
        Next
    End Sub

    Private Function IsSectionHatch(uf As UFSession, tag As Tag) As Boolean
        Dim kind, subtype As Integer
        uf.Obj.AskTypeAndSubtype(tag, kind, subtype)
        If kind = UFConstants.UF_drafting_entity_type AndAlso subtype = UFConstants.UF_draft_crosshatch_subtype Then Return True
        If kind = UFConstants.UF_solid_section_type Then
            Dim pattern As Tag = Tag.Null
            uf.Draw.AskXhatchOfSxsolid(tag, pattern)
            Return pattern <> Tag.Null
        End If
        Return False
    End Function

    Private Function SectionWall(uf As UFSession, edge As Tag) As Double()
        Dim curve As Tag = SectionEdgeCurve(uf, edge)
        If curve = Tag.Null Then Return Nothing
        Dim evaluator As IntPtr = IntPtr.Zero
        uf.Eval.Initialize(curve, evaluator)
        Try
            Dim straight As Boolean
            uf.Eval.IsLine(evaluator, straight)
            If Not straight Then Return Nothing
            Dim limits(1), first(2), last(2), derivatives(2) As Double
            uf.Eval.AskLimits(evaluator, limits)
            uf.Eval.Evaluate(evaluator, 0, limits(0), first, derivatives)
            uf.Eval.Evaluate(evaluator, 0, limits(1), last, derivatives)
            If Math.Abs(first(0)) > 0.002 OrElse Math.Abs(last(0)) > 0.002 OrElse Math.Abs(first(1) - last(1)) > 0.002 OrElse
                    Math.Abs(first(2) - last(2)) < 0.002 Then Return Nothing
            Return New Double() {(first(1) + last(1)) / 2, Math.Min(first(2), last(2)), Math.Max(first(2), last(2))}
        Finally
            uf.Eval.Free(evaluator)
        End Try
    End Function

    Private Function BoreWallAssociations(uf As UFSession, dimension As Dimension) As Double()
        Dim count As Integer
        Dim links As UFDrf.ObjectAssocData() = Nothing
        uf.Drf.AskAssociativityData(dimension.Tag, count, links)
        Dim heights As New SortedSet(Of Double)()
        For index As Integer = 0 To count - 1
            Dim link As UFDrf.ObjectAssocData = links(index)
            If link.object_view = Tag.Null OrElse AttributeText(TryCast(NXObjectManager.Get(link.object_view), NXObject), DrawingView) <> "front" Then Continue For
            For Each edge As Tag In New Tag() {link.assoc_object_1, link.assoc_object_2}
                If edge = Tag.Null Then Continue For
                Dim wall As Double() = SectionWall(uf, edge)
                If wall IsNot Nothing Then heights.Add(wall(0))
            Next
        Next
        Return New List(Of Double)(heights).ToArray()
    End Function

    Private Sub ReportShaftSection(uf As UFSession, part As Part, view As DraftingView, result As XmlElement)
        Dim cut As Tag = Tag.Null
        Do
            uf.Obj.CycleObjsInPart(part.Tag, UFConstants.UF_section_line_type, cut)
            If cut = Tag.Null Then Exit Do
            Dim kind, subtype As Integer
            uf.Obj.AskTypeAndSubtype(cut, kind, subtype)
            If subtype <> UFConstants.UF_breakline_subtype Then Continue Do
            Dim owner As Tag = Tag.Null
            Dim data As UFDraw.BreakoutData
            uf.Draw.AskBreakoutData(cut, owner, data)
            If owner <> view.Tag Then Continue Do
            Dim floor As Point = TryCast(NXObjectManager.Get(data.base_point), Point)
            If floor Is Nothing OrElse data.num_curves <> 4 Then Throw New InvalidOperationException("NX lost its shaft section floor or boundary")

            Dim row As XmlElement = Child(result, "shaft_section")
            row.SetAttribute("view", "front")
            row.SetAttribute("offset", FormatNumber(floor.Coordinates.X))
            row.SetAttribute("through_model", If(data.cut_thru_model, "true", "false"))
            Dim count As Integer
            Dim displayed As Tag() = Nothing
            uf.Draw.AskDisplayedObjects(view.Tag, count, displayed)
            Dim hatched As Boolean = False
            For index As Integer = 0 To count - 1
                Dim tag As Tag = displayed(index)
                If Not hatched Then hatched = IsSectionHatch(uf, tag)
                Dim wall As Double() = SectionWall(uf, tag)
                If wall Is Nothing Then Continue For
                If Not hatched Then
                    Dim group As Tag = Tag.Null
                    Dim groupKind, groupSubtype As Integer
                    uf.Draw.AskGroupOfCurve(SectionEdgeCurve(uf, tag), group, groupKind, groupSubtype)
                    If group <> Tag.Null AndAlso groupKind = UFConstants.UF_solid_section_type Then hatched = IsSectionHatch(uf, group)
                End If
                Dim edge As XmlElement = Child(row, "wall")
                edge.SetAttribute("height", FormatNumber(wall(0)))
                edge.SetAttribute("axial_bounds", Values(New Double() {wall(1), wall(2)}))
            Next
            row.SetAttribute("hatched", If(hatched AndAlso view.Style.Section.CrossHatch, "true", "false"))
        Loop
    End Sub

    Private Sub ReportBrokenShaft(uf As UFSession, part As Part, sheet As DraftingDrawingSheet, view As DraftingView, length As Double, result As XmlElement)
        Dim pieces As DraftingView() = BrokenPieces(uf, view)
        Dim cuts As New List(Of Double())()
        Dim visible As New Dictionary(Of Double, Boolean)()
        Dim valid As Boolean = Not view.IsOutOfDate
        For Each cut As ViewBreak In view.ViewBreaks
            Dim builder As BrokenViewBuilder = part.DraftingViews.CreateBrokenViewBuilder(cut)
            Try
                Dim first As Point = builder.BreakLine1ModelAnchor
                Dim second As Point = builder.BreakLine2ModelAnchor
                If first Is Nothing OrElse second Is Nothing Then
                    Throw New InvalidOperationException("NX shaft view break lost its model anchors")
                End If
                Dim a As Double = Math.Min(first.Coordinates.Z, second.Coordinates.Z)
                Dim b As Double = Math.Max(first.Coordinates.Z, second.Coordinates.Z)
                cuts.Add(New Double() {a, b})
                visible.Add(a, builder.BreakVisibility AndAlso Not builder.Suppress AndAlso builder.Repetition = 1 AndAlso
                    builder.BreakType = BrokenViewBuilder.TypeBreak.Regular AndAlso builder.BreakLineType = BrokenViewBuilder.BreakLineStyle.SolidRod)
            Finally
                builder.Destroy()
            End Try
        Next
        cuts.Sort(Function(a As Double(), b As Double()) a(0).CompareTo(b(0)))
        valid = valid AndAlso cuts.Count + 1 = pieces.Length
        Dim left As Double() = AxialProjection(uf, pieces(0), 0.0)
        Dim right As Double() = AxialProjection(uf, pieces(pieces.Length - 1), length)
        Dim scale As Double = AxialProjection(uf, pieces(0), 1.0)(0) - left(0)
        For Each piece As DraftingView In pieces
            Dim a As Double() = AxialProjection(uf, piece, 0.0)
            Dim b As Double() = AxialProjection(uf, piece, 1.0)
            valid = valid AndAlso Not piece.IsOutOfDate AndAlso Math.Abs(a(1) - left(1)) <= 0.05 AndAlso
                Math.Abs(b(1) - a(1)) <= 0.0001 AndAlso Math.Abs(b(0) - a(0) - scale) <= 0.0001
        Next
        Dim row As XmlElement = Child(result, "broken_view")
        row.SetAttribute("view", AttributeText(view, DrawingView))
        row.SetAttribute("pieces", pieces.Length.ToString(Culture))
        row.SetAttribute("sheet_width", FormatNumber(sheet.Length))
        row.SetAttribute("scale", FormatNumber(scale))
        row.SetAttribute("left", FormatNumber(left(0)))
        row.SetAttribute("right", FormatNumber(right(0)))
        row.SetAttribute("center_y", FormatNumber((left(1) + right(1)) / 2))
        row.SetAttribute("valid", If(valid, "true", "false"))
        If cuts.Count + 1 <> pieces.Length Then Return
        For index As Integer = 0 To cuts.Count - 1
            Dim cut As Double() = cuts(index)
            Dim gap As Double = AxialProjection(uf, pieces(index + 1), cut(1))(0) - AxialProjection(uf, pieces(index), cut(0))(0)
            Dim data As XmlElement = Child(row, "break")
            data.SetAttribute("start", FormatNumber(cut(0)))
            data.SetAttribute("end", FormatNumber(cut(1)))
            data.SetAttribute("gap", FormatNumber(gap))
            data.SetAttribute("visible", If(visible(cut(0)), "true", "false"))
        Next
    End Sub

    Private Function NominalText(dimension As Dimension) As Boolean
        Dim main As String() = Nothing
        Dim dual As String() = Nothing
        dimension.GetDimensionText(main, dual)
        If dimension.IsApproximate() OrElse main Is Nothing OrElse main.Length <> 1 Then Return False
        Dim text As String = Regex.Replace(main(0), "<[^>]+>", "").Trim()
        If text = "<>" Then Return True ' NX live-value token rather than stored user text.
        text = text.TrimStart(ChrW(&H2300), ChrW(&HD8), ChrW(&H3A6)).TrimStart()
        Dim numeric As Match = Regex.Match(text, "^[-+]?(?:\d+(?:[.,]\d*)?|[.,]\d+)$")
        Dim shown As Double
        Return numeric.Success AndAlso Double.TryParse(numeric.Value.Replace(",", "."), NumberStyles.Float, Culture, shown) AndAlso
            Math.Abs(shown - dimension.ComputedSize) <= 0.0051
    End Function

    Private Function DrawingPoint(node As XmlElement) As Double()
        Dim xy As Double() = ReadValues(node, "origin")
        Return New Double() {xy(0), xy(1), 0}
    End Function

    Private Sub ExportPDF(part As Part, request As XmlElement)
        Dim pdf As PrintPDFBuilder = part.PlotManager.CreatePrintPdfbuilder()
        Try
            Dim sheets As New List(Of NXObject)()
            For Each sheet As DraftingDrawingSheet In part.DraftingDrawingSheets.ToArray()
                sheets.Add(sheet)
            Next
            pdf.SourceBuilder.SetSheets(sheets.ToArray())
            pdf.Filename = request.GetAttribute("output")
            pdf.Size = PrintPDFBuilder.SizeOption.FullScale
            pdf.Units = PrintPDFBuilder.UnitsOption.Metric
            pdf.Colors = PrintPDFBuilder.Color.BlackOnWhite
            pdf.Scale = 1.0
            pdf.Commit()
        Finally
            pdf.Destroy()
        End Try
    End Sub

    Private Function BuildAssembly(active As Session, request As XmlElement) As Part
        ConfigureLoad(active, request.GetAttribute("package"))
        Dim part As Part = NewModel(active, request)

        Dim occurrences As New Dictionary(Of String, Component)(StringComparer.Ordinal)
        For Each entry As XmlElement In request.SelectNodes("group/member")
            Dim coords As Double() = ReadValues(entry, "origin")
            Dim axes As Double() = ReadValues(entry, "axes")
            Dim origin As New Point3d(coords(0), coords(1), coords(2))
            ' NX stores its X, Y and Z basis vectors consecutively in Matrix3x3.
            Dim orientation As New Matrix3x3 With {.Xx = axes(0), .Xy = axes(1), .Xz = axes(2),
                .Yx = axes(3), .Yy = axes(4), .Yz = axes(5), .Zx = axes(6), .Zy = axes(7), .Zz = axes(8)}
            Dim name As String = entry.GetAttribute("instance")
            Dim memberPath As String = entry.GetAttribute("source")
            Dim status As PartLoadStatus = Nothing
            Dim added As Component = part.ComponentAssembly.AddComponent(memberPath, "Entire Part",
                                                                          name, origin, orientation, -1, status)
            Try
                If added Is Nothing OrElse status.NumberUnloadedParts <> 0 OrElse Not SamePath(PrototypePath(added), memberPath) Then
                    Throw New InvalidOperationException("NX did not load the planned component " & memberPath)
                End If
            Finally
                status.Dispose()
            End Try
            part.ComponentAssembly.SetEntirePartRefset(added)
            added.SetInstanceUserAttribute(InstanceAttribute, -1, name, Update.Option.Later)
            occurrences.Add(name, added)
        Next

        Dim positioner As ComponentPositioner = part.ComponentAssembly.Positioner
        positioner.PrimaryArrangement = part.ComponentAssembly.ActiveArrangement
        positioner.BeginAssemblyConstraints()
        Try
            Dim network As ComponentNetwork = DirectCast(positioner.EstablishNetwork(), ComponentNetwork)
            network.MoveObjectsState = True
            For Each group As XmlElement In request.SelectNodes("group")
                Dim anchor As Component = occurrences(group.GetAttribute("root"))
                If anchor.FixConstraint Is Nothing Then
                    Dim fix As Constraint = positioner.CreateConstraint(True)
                    fix.ConstraintType = Constraint.Type.Fix
                    fix.CreateConstraintReference(anchor, anchor, False, False, False)
                End If
                Dim members As XmlNodeList = group.SelectNodes("member")
                If members.Count < 2 Then Continue For
                Dim bond As Constraint = positioner.CreateConstraint(True)
                bond.ConstraintType = Constraint.Type.Bond
                For Each entry As XmlElement In members
                    Dim item As Component = occurrences(entry.GetAttribute("instance"))
                    bond.CreateConstraintReference(item, item, False, False, False)
                Next
            Next
            network.Solve()
            network.ApplyToModel()
        Finally
            positioner.ClearNetwork()
            positioner.EndAssemblyConstraints()
        End Try
        Return part
    End Function

    Private Sub ReportAssembly(part As Part, uf As UFSession, package As String, result As XmlElement)
        Dim root As Component = part.ComponentAssembly.RootComponent
        RequirePackage(root, package)
        result.SetAttribute("generated_by", AttributeText(part, ReleaseAttribute))
        result.SetAttribute("kind", "assembly")
        result.SetAttribute("name", part.Leaf)
        ReportComponents(root, result)
        For Each item As Constraint In part.ComponentAssembly.Positioner.Constraints.ToArray()
            Dim output As XmlElement = Child(result, "constraint")
            output.SetAttribute("type", item.ConstraintType.ToString())
            output.SetAttribute("status", item.GetConstraintStatus().ToString())
            For Each reference As ConstraintReference In item.GetReferences()
                Dim member As XmlElement = Child(output, "member")
                member.SetAttribute("instance", InstanceName(DirectCast(reference.GetMovableObject(), Component)))
            Next
        Next

        Dim bounds As Double() = {Double.PositiveInfinity, Double.PositiveInfinity, Double.PositiveInfinity,
                                  Double.NegativeInfinity, Double.NegativeInfinity, Double.NegativeInfinity}
        For Each item As Component In root.GetChildren()
            For Each occurrence As Tag In BodyOccurrences(item)
                Dim box(5) As Double
                uf.Modl.AskBoundingBox(occurrence, box)
                For axis As Integer = 0 To 2
                    bounds(axis) = Math.Min(bounds(axis), box(axis))
                    bounds(axis + 3) = Math.Max(bounds(axis + 3), box(axis + 3))
                Next
            Next
        Next
        Child(result, "envelope").SetAttribute("bounds", Values(bounds))
    End Sub

    Private Sub ReportComponents(root As Component, result As XmlElement)
        For Each item As Component In root.GetChildren()
            Dim entry As XmlElement = Child(result, "component")
            Dim origin As Point3d
            Dim orientation As Matrix3x3
            item.GetPosition(origin, orientation)
            entry.SetAttribute("instance", InstanceName(item))
            entry.SetAttribute("source", PrototypePath(item))
            entry.SetAttribute("origin", Values(New Double() {origin.X, origin.Y, origin.Z}))
            entry.SetAttribute("axes", Values(New Double() {orientation.Xx, orientation.Xy, orientation.Xz,
                 orientation.Yx, orientation.Yy, orientation.Yz, orientation.Zx, orientation.Zy, orientation.Zz}))
        Next
    End Sub

    Private Sub RequirePackage(root As Component, package As String)
        For Each item As Component In root.GetChildren()
            Dim parentDir As String = Path.GetDirectoryName(PrototypePath(item))
            If Not SamePath(parentDir, package) Then
                Throw New InvalidOperationException("NX loaded a component outside the assembly package: " & PrototypePath(item))
            End If
            RequirePackage(item, package)
        Next
    End Sub

    Private Function PrototypePath(item As Component) As String
        Dim prototype As BasePart = TryCast(item.Prototype, BasePart)
        If prototype Is Nothing OrElse String.IsNullOrEmpty(prototype.FullPath) Then
            Throw New InvalidOperationException("NX could not resolve the prototype for " & item.Name)
        End If
        Return Path.GetFullPath(prototype.FullPath)
    End Function

    Private Function InstanceName(item As Component) As String
        If item.HasInstanceUserAttribute(InstanceAttribute, NXObject.AttributeType.String, -1) Then
            Return item.GetInstanceStringUserAttribute(InstanceAttribute, -1)
        End If
        Return item.Name
    End Function

    Private Function SamePath(left As String, right As String) As Boolean
        Return String.Equals(Path.GetFullPath(left), Path.GetFullPath(right), StringComparison.OrdinalIgnoreCase)
    End Function

    Private Function BodyOccurrences(item As Component) As List(Of Tag)
        Dim geometry As New List(Of Tag)()
        Dim prototype As Part = DirectCast(item.Prototype, Part)
        For Each body As Body In prototype.Bodies
            If Not body.IsSolidBody Then Continue For
            Dim occurrence As Body = TryCast(item.FindOccurrence(body), Body)
            If occurrence Is Nothing Then Throw New InvalidOperationException("NX could not resolve a solid occurrence for " & item.Name)
            geometry.Add(occurrence.Tag)
        Next
        For Each child As Component In item.GetChildren()
            geometry.AddRange(BodyOccurrences(child))
        Next
        If geometry.Count = 0 Then Throw New InvalidOperationException("No solid occurrences for " & item.Name)
        Return geometry
    End Function

    Private Sub ReportInterference(active As Session, uf As UFSession, root As Component, result As XmlElement)
        Dim data As XmlElement = Child(result, "interference")
        Dim components As Component() = root.GetChildren()
        Dim bodies As New List(Of Tag())()
        For Each item As Component In components
            bodies.Add(BodyOccurrences(item).ToArray())
        Next
        For first As Integer = 0 To components.Length - 2
            For second As Integer = first + 1 To components.Length - 1
                If Interfere(uf, bodies(first), bodies(second)) Then
                    Dim hit As XmlElement = Child(data, "pair")
                    hit.SetAttribute("first", InstanceName(components(first)))
                    hit.SetAttribute("second", InstanceName(components(second)))
                End If
            Next
        Next
        UpdatePart(active) ' Releases temporary objects left by UF_MODL_check_interference.
    End Sub

    Private Function Interfere(uf As UFSession, targets As Tag(), tools As Tag()) As Boolean
        Dim overlap As Boolean = False
        For Each target As Tag In targets
            Dim results(tools.Length - 1) As Integer
            uf.Modl.CheckInterference(target, tools.Length, tools, results)
            For Each status As Integer In results
                Select Case status
                    Case 1
                        overlap = True
                    Case 2, 3 ' Clear or coincident contact without penetration.
                    Case Else
                        Throw New InvalidOperationException("NX returned an unknown interference status")
                End Select
            Next
        Next
        Return overlap
    End Function

    Private Function NewModel(active As Session, request As XmlElement) As Part
        Dim part As Part = active.Parts.NewDisplay(request.GetAttribute("output"), Part.Units.Millimeters)
        part.SetUserAttribute(ReleaseAttribute, -1, request.GetAttribute("version"), Update.Option.Later)
        part.SetUserAttribute("PartNo", -1, request.GetAttribute("part_no"), Update.Option.Later)
        part.SetUserAttribute("Title", -1, request.GetAttribute("title"), Update.Option.Later)
        part.SetUserAttribute("CADMCP_Material", -1, request.GetAttribute("material"), Update.Option.Later)
        Return part
    End Function

    Private Function BuildShaft(active As Session, uf As UFSession, request As XmlElement) As Part
        Dim part As Part = NewModel(active, request)
        part.SetUserAttribute(PartProfile, -1, "shaft", Update.Option.Later)
        Dim units As Unit = part.UnitCollection.GetBase("Length")
        Dim optionModel As SmartObject.UpdateOption = SmartObject.UpdateOption.WithinModeling
        Dim zero As Scalar = part.Scalars.CreateScalar(0.0, Scalar.DimensionalityType.Length, optionModel)
        Dim direction As Direction = part.Directions.CreateDirection(New Point3d(0, 0, 0), New Vector3d(0, 0, 1), optionModel)
        Dim precedingLengths As New List(Of String)()
        Dim length As Double = 0.0
        For Each stepNode As XmlElement In request.SelectNodes("step")
            Dim index As String = stepNode.GetAttribute("index")
            Dim lengthName As String = ShaftLength & index
            Dim diameterName As String = ShaftDiameter & index
            part.Expressions.CreateWithUnits(lengthName & "=" & stepNode.GetAttribute("length"), units)
            part.Expressions.CreateWithUnits(diameterName & "=" & stepNode.GetAttribute("diameter"), units)
            Dim height As Scalar = zero
            If precedingLengths.Count <> 0 Then
                Dim offset As Expression = part.Expressions.CreateSystemExpressionWithUnits(String.Join("+", precedingLengths), units)
                height = part.Scalars.CreateScalarExpression(offset, Scalar.DimensionalityType.Length, optionModel)
            End If
            Dim origin As Point = part.Points.CreatePoint(zero, zero, height, optionModel)
            Dim builder As CylinderBuilder = part.Features.CreateCylinderBuilder(Nothing)
            Try
                builder.Type = CylinderBuilder.Types.AxisDiameterAndHeight
                builder.ParentAssociativity = True
                builder.Axis = part.Axes.CreateAxis(origin, direction, optionModel)
                builder.Diameter.RightHandSide = diameterName
                builder.Height.RightHandSide = lengthName
                If precedingLengths.Count = 0 Then
                    builder.BooleanOption.Type = GeometricUtilities.BooleanOperation.BooleanType.Create
                Else
                    builder.BooleanOption.Type = GeometricUtilities.BooleanOperation.BooleanType.Unite
                    builder.BooleanOption.SetTargetBodies(New Body() {SolidBody(part)})
                End If
                Dim feature As Feature = builder.CommitFeature()
                feature.SetName(If(precedingLengths.Count = 0, "Base", "ShaftStep_" & index))
                feature.SetUserAttribute(ShaftIndex, -1, index, Update.Option.Later)
            Finally
                builder.Destroy()
            End Try
            precedingLengths.Add(lengthName)
            length += Number(stepNode, "length")
        Next
        Dim bore As XmlElement = TryCast(request.SelectSingleNode("bore"), XmlElement)
        If bore IsNot Nothing Then
            UpdatePart(active)
            part.SetUserAttribute(ShaftHasBore, -1, "true", Update.Option.Later)
            part.Expressions.CreateWithUnits(ShaftBoreDiameter & "=" & bore.GetAttribute("diameter"), units)
            Dim body As Body = SolidBody(part)
            Dim startFace As Face = HorizontalFace(uf, body, 0.0)
            Dim endFace As Face = HorizontalFace(uf, body, length)
            Dim tag As Tag = Tag.Null
            uf.Modl.CreateSimpleHole(New Double() {0.0, 0.0, 0.0}, New Double() {0.0, 0.0, 1.0}, ShaftBoreDiameter,
                FormatNumber(length), "118", startFace.Tag, endFace.Tag, tag)
            Dim feature As Feature = DirectCast(NXObjectManager.Get(tag), Feature)
            feature.SetName("ThroughBore")
            feature.SetUserAttribute(HoleGroupAttribute, -1, bore.GetAttribute("name"), Update.Option.Later)
            feature.SetUserAttribute(HoleParameterAttribute, -1, ShaftBoreDiameter, Update.Option.Later)
            RequireExpressionLink(feature, ShaftBoreDiameter)
        End If
        Return part
    End Function

    Private Function BuildPlate(active As Session, uf As UFSession, request As XmlElement) As Part
        Dim part As Part = NewModel(active, request)

        Dim lengthUnits As Unit = part.UnitCollection.GetBase("Length")
        part.Expressions.CreateWithUnits(Thickness & "=" & request.GetAttribute("thickness"), lengthUnits)
        Dim block As BlockFeatureBuilder = part.Features.CreateBlockFeatureBuilder(Nothing)
        Try
            block.Type = BlockFeatureBuilder.Types.OriginAndEdgeLengths
            block.BooleanOption.Type = GeometricUtilities.BooleanOperation.BooleanType.Create
            block.SetOriginAndLengths(New Point3d(Number(request, "min_x"), Number(request, "min_y"), Number(request, "min_z")),
                                      request.GetAttribute("length"), request.GetAttribute("width"), Thickness)
            Dim base As Feature = block.CommitFeature()
            base.SetName("Base")
            RequireExpressionLink(base, Thickness)
        Finally
            block.Destroy()
        End Try

        Dim zMin As Double = Number(request, "min_z")
        Dim zMax As Double = Number(request, "max_z")
        Dim groupIndex As Integer = 0
        For Each group As XmlElement In request.SelectNodes("group")
            groupIndex += 1
            Dim diameter As String = group.GetAttribute("parameter")
            part.Expressions.CreateWithUnits(diameter & "=" & group.GetAttribute("diameter"), lengthUnits)
            Dim top As Boolean = group.GetAttribute("side") = "top"
            Dim start As Double = If(top, zMax, zMin)
            Dim finish As Double = If(top, zMin, zMax)
            Dim holeIndex As Integer = 0
            For Each center As XmlElement In group.SelectNodes("center")
                holeIndex += 1
                Dim body As Body = SolidBody(part)
                Dim startFace As Face = HorizontalFace(uf, body, start)
                Dim endFace As Face = HorizontalFace(uf, body, finish)
                Dim point() As Double = {Number(center, "x"), Number(center, "y"), start}
                Dim direction() As Double = {0.0, 0.0, If(top, -1.0, 1.0)}
                Dim holeTag As Tag = Tag.Null
                ' The terminal face makes the hole through, independent of the nominal depth argument.
                uf.Modl.CreateSimpleHole(point, direction, diameter, request.GetAttribute("thickness"), "118", startFace.Tag, endFace.Tag, holeTag)
                Dim feature As Feature = DirectCast(NXObjectManager.Get(holeTag), Feature)
                feature.SetName("Hole_" & groupIndex.ToString(Culture) & "_" & holeIndex.ToString(Culture))
                feature.SetUserAttribute(HoleGroupAttribute, -1, group.GetAttribute("name"), Update.Option.Later)
                feature.SetUserAttribute(HoleParameterAttribute, -1, diameter, Update.Option.Later)
                RequireExpressionLink(feature, diameter)
            Next
        Next
        Return part
    End Function

    Private Sub RequireExpressionLink(feature As Feature, name As String)
        For Each expression As Expression In feature.GetExpressions()
            If String.Equals(expression.RightHandSide.Trim(), name, StringComparison.OrdinalIgnoreCase) Then Return
        Next
        Throw New InvalidOperationException("NX did not link " & feature.Name & " to " & name)
    End Sub

    Private Function SolidBody(part As Part) As Body
        Dim solid As Body = Nothing
        For Each body As Body In part.Bodies
            If Not body.IsSolidBody Then Continue For
            If solid IsNot Nothing Then Throw New InvalidOperationException("More than one NX solid body")
            solid = body
        Next
        If solid Is Nothing Then Throw New InvalidOperationException("No NX solid body")
        Return solid
    End Function

    Private Function HorizontalFace(uf As UFSession, body As Body, z As Double) As Face
        For Each face As Face In body.GetFaces()
            Dim kind, normalSign As Integer
            Dim point(2), axis(2), bounds(5), radius, secondary As Double
            uf.Modl.AskFaceData(face.Tag, kind, point, axis, bounds, radius, secondary, normalSign)
            If kind = PlanarFace AndAlso Math.Abs(Math.Abs(axis(2)) - 1.0) < 0.000001 AndAlso Math.Abs(point(2) - z) < 0.000001 Then
                Return face
            End If
        Next
        Throw New InvalidOperationException("NX did not retain the horizontal plate face at Z=" & FormatNumber(z))
    End Function

    Private Sub MeasurePart(part As Part, uf As UFSession, result As XmlElement)
        Dim body As Body = SolidBody(part)
        Dim bounds(5), properties(46), statistics(12), convergence(10) As Double
        uf.Modl.AskBoundingBox(body.Tag, bounds)
        convergence(0) = 0.999
        ' UF analysis 1 measures solids, unit option 4 gives m³ at index 1.
        uf.Modl.AskMassProps3d(New Tag() {body.Tag}, 1, 1, 4, 1.0, 1, convergence, properties, statistics)
        Dim solid As XmlElement = Child(result, "solid")
        solid.SetAttribute("bounds", Values(bounds))
        solid.SetAttribute("volume", FormatNumber(properties(1) * 1000000000.0))
        result.SetAttribute("name", part.Leaf)
        result.SetAttribute("generated_by", AttributeText(part, ReleaseAttribute))
        Dim shaft As Boolean = AttributeText(part, PartProfile) = "shaft"
        If shaft Then
            result.SetAttribute("profile", "shaft")
            If AttributeText(part, ShaftHasBore) = "true" Then result.SetAttribute("shaft_bore", "true")
            ReportShaftSurfaces(uf, body, result)
        End If
        For Each feature As Feature In part.Features
            Dim entry As XmlElement = Child(result, "feature")
            entry.SetAttribute("name", feature.Name)
            entry.SetAttribute("type", feature.FeatureType)
            entry.SetAttribute("suppressed", If(feature.Suppressed, "true", "false"))
            Dim shaftStep As String = AttributeText(feature, ShaftIndex)
            If shaft AndAlso shaftStep <> "" AndAlso Not feature.Suppressed Then ReportShaftStep(part, feature, shaftStep, result)
            Dim group As String = AttributeText(feature, HoleGroupAttribute)
            If group = "" OrElse feature.Suppressed Then Continue For
            Dim parameter As String = AttributeText(feature, HoleParameterAttribute)
            RequireExpressionLink(feature, parameter)
            MeasureHole(uf, feature, group, parameter, result)
        Next
        For Each expression As Expression In part.Expressions
            If Not Editable(expression) Then Continue For
            Dim variable As XmlElement = Child(result, "variable")
            variable.SetAttribute("name", expression.Name)
            variable.SetAttribute("value", FormatNumber(expression.Value))
        Next
    End Sub

    Private Sub ReportShaftStep(part As Part, feature As Feature, index As String, result As XmlElement)
        Dim builder As CylinderBuilder = part.Features.CreateCylinderBuilder(feature)
        Try
            If Not builder.ParentAssociativity OrElse builder.Axis Is Nothing OrElse builder.Axis.Point Is Nothing OrElse
                    builder.Height.RightHandSide.Trim() <> ShaftLength & index OrElse
                    builder.Diameter.RightHandSide.Trim() <> ShaftDiameter & index Then
                Throw New InvalidOperationException("NX shaft step lost its axis or dimension links: " & feature.Name)
            End If
            Dim origin As Point3d = builder.Axis.Point.Coordinates
            Dim direction As Vector3d = builder.Axis.DirectionVector
            If Math.Abs(origin.X) > 0.000001 OrElse Math.Abs(origin.Y) > 0.000001 OrElse
                    Math.Abs(direction.X) > 0.000001 OrElse Math.Abs(direction.Y) > 0.000001 OrElse
                    Math.Abs(direction.Z - 1.0) > 0.000001 OrElse builder.ReverseDirection Then
                Throw New InvalidOperationException("NX shaft step left the +Z axis: " & feature.Name)
            End If
            WriteShaftStep(result, feature.Name, index, origin.Z, builder.Height.Value, builder.Diameter.Value)
        Finally
            builder.Destroy()
        End Try
    End Sub

    Private Sub WriteShaftStep(result As XmlElement, name As String, index As String, z As Double, length As Double, diameter As Double)
        Dim entry As XmlElement = Child(result, "shaft_step")
        entry.SetAttribute("index", index)
        entry.SetAttribute("feature", name)
        entry.SetAttribute("z", FormatNumber(z))
        entry.SetAttribute("length", FormatNumber(length))
        entry.SetAttribute("diameter", FormatNumber(diameter))
    End Sub

    Private Sub ReportShaftSurfaces(uf As UFSession, body As Body, result As XmlElement)
        For Each face As Face In body.GetFaces()
            Dim kind, normalSign As Integer
            Dim point(2), axis(2), bounds(5), radius, secondary As Double
            uf.Modl.AskFaceData(face.Tag, kind, point, axis, bounds, radius, secondary, normalSign)
            If kind = PlanarFace Then Continue For
            If kind <> CylindricalFace OrElse Math.Abs(point(0)) > 0.000001 OrElse Math.Abs(point(1)) > 0.000001 OrElse
                    Math.Abs(Math.Abs(axis(2)) - 1.0) > 0.000001 Then
                Throw New InvalidOperationException("NX shaft contains a face outside its coaxial profile")
            End If
            Dim entry As XmlElement = Child(result, "shaft_surface")
            entry.SetAttribute("zmin", FormatNumber(bounds(2)))
            entry.SetAttribute("zmax", FormatNumber(bounds(5)))
            entry.SetAttribute("diameter", FormatNumber(radius * 2.0))
        Next
    End Sub

    Private Sub MeasureHole(uf As UFSession, feature As Feature, group As String, parameter As String, result As XmlElement)
        Dim found As Boolean = False
        For Each face As Face In feature.GetFaces()
            Dim kind, normalSign As Integer
            Dim point(2), axis(2), bounds(5), radius, secondary As Double
            uf.Modl.AskFaceData(face.Tag, kind, point, axis, bounds, radius, secondary, normalSign)
            If kind <> CylindricalFace OrElse Math.Abs(Math.Abs(axis(2)) - 1.0) >= 0.000001 Then Continue For
            If found Then Throw New InvalidOperationException("Ambiguous NX cylindrical faces for " & feature.Name)
            found = True
            Dim hole As XmlElement = Child(result, "hole")
            hole.SetAttribute("group", group)
            hole.SetAttribute("parameter", parameter)
            hole.SetAttribute("feature", feature.Name)
            hole.SetAttribute("id", feature.JournalIdentifier)
            hole.SetAttribute("center", Values(New Double() {point(0), point(1)}))
            hole.SetAttribute("depth", Values(New Double() {bounds(2), bounds(5)}))
            hole.SetAttribute("diameter", FormatNumber(2.0 * radius))
        Next
        If Not found Then Throw New InvalidOperationException("NX did not retain the cylindrical wall for " & feature.Name)
    End Sub

    Private Function Editable(expression As Expression) As Boolean
        Dim number As Double
        Return (expression.Name = Thickness OrElse expression.Name = ShaftBoreDiameter OrElse expression.Name.StartsWith(DiameterPrefix, StringComparison.Ordinal) OrElse
                Regex.IsMatch(expression.Name, "^CADMCP_Shaft[LD][1-9][0-9]*$")) AndAlso
            Double.TryParse(expression.RightHandSide.Trim(), NumberStyles.Float, Culture, number)
    End Function

    Private Sub UpdatePart(active As Session)
        Dim mark As Session.UndoMarkId = active.SetUndoMark(Session.MarkVisibility.Invisible, "CADMCP regenerate")
        Try
            If active.UpdateManager.DoUpdate(mark) <> 0 Then Throw New InvalidOperationException("NX did not complete the native update")
        Finally
            active.DeleteUndoMark(mark, Nothing)
        End Try
    End Sub

    Private Sub SavePart(part As Part)
        RequireSaved(part.Save(BasePart.SaveComponents.False, BasePart.CloseAfterSave.False))
    End Sub

    Private Sub RequireSaved(status As PartSaveStatus)
        Try
            If status.NumberUnsavedParts <> 0 OrElse status.NumberUnsavedObjects <> 0 Then
                Throw New IOException("NX did not save the native part")
            End If
        Finally
            status.Dispose()
        End Try
    End Sub

    Private Sub ExportStep(active As Session, request As XmlElement)
        Dim stepOut As StepCreator = active.DexManager.CreateStepCreator()
        Try
            If request.HasAttribute("settings") Then stepOut.SettingsFile = request.GetAttribute("settings")
            stepOut.ExportAs = StepCreator.ExportAsOption.Ap242
            stepOut.ExportFrom = StepCreator.ExportFromOption.DisplayPart
            stepOut.ExportExtRef = False
            stepOut.InputFile = request.GetAttribute("source")
            stepOut.OutputFile = request.GetAttribute("output")
            stepOut.ObjectTypes.Solids = True
            stepOut.FileSaveFlag = False
            stepOut.ProcessHoldFlag = True
            stepOut.Commit()
        Finally
            stepOut.Destroy()
        End Try
    End Sub

    Private Function AttributeText(obj As NXObject, name As String) As String
        Return If(obj IsNot Nothing AndAlso obj.HasUserAttribute(name, NXObject.AttributeType.String, -1), obj.GetStringUserAttribute(name, -1), "")
    End Function

    Private Function Child(parent As XmlElement, name As String) As XmlElement
        Dim node As XmlElement = parent.OwnerDocument.CreateElement(name)
        parent.AppendChild(node)
        Return node
    End Function

    Private Function Number(node As XmlElement, key As String) As Double
        Return Double.Parse(node.GetAttribute(key), Culture)
    End Function

    Private Function ReadValues(node As XmlElement, key As String) As Double()
        Return Array.ConvertAll(Of String, Double)(node.GetAttribute(key).Split(" "c), Function(value) Double.Parse(value, Culture))
    End Function

    Private Function FormatNumber(value As Double) As String
        Return value.ToString("R", Culture)
    End Function

    Private Function Values(items As Double()) As String
        Return String.Join(" ", Array.ConvertAll(Of Double, String)(items, AddressOf FormatNumber))
    End Function
End Module
