package com.konit.hankovillage

import android.util.Log
import android.widget.Toast
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.List
import androidx.compose.material.icons.filled.Person
import androidx.compose.material.icons.filled.Share
import androidx.compose.material.icons.filled.ShoppingBag
import androidx.compose.material.icons.filled.Timer
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarDefaults
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.NavigationBarItemDefaults
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.credentials.ClearCredentialStateRequest
import androidx.credentials.CredentialManager
import androidx.navigation.compose.NavHost
import androidx.navigation.compose.composable
import androidx.navigation.compose.currentBackStackEntryAsState
import androidx.navigation.compose.rememberNavController
import com.kakao.sdk.user.UserApiClient
import com.konit.hankovillage.data.local.GuestProjectStorage
import com.konit.hankovillage.network.RefreshRequest
import com.konit.hankovillage.network.RetrofitInstance
import com.konit.hankovillage.network.SessionManager
import com.konit.hankovillage.ui.auth.LoginScreen
import com.konit.hankovillage.ui.auth.SignupScreen
import com.konit.hankovillage.ui.auth.UserSession
import com.konit.hankovillage.ui.community.CommentData
import com.konit.hankovillage.ui.community.CommunityCategory
import com.konit.hankovillage.ui.community.CommunityScreen
import com.konit.hankovillage.ui.community.PostData
import com.konit.hankovillage.ui.counter.CounterScreen
import com.konit.hankovillage.ui.counter.PendingCounterStorage
import com.konit.hankovillage.ui.counter.ProjectCounterUpdateRequest
import com.konit.hankovillage.ui.counter.ProjectData
import com.konit.hankovillage.ui.counter.ProjectDataSaver
import com.konit.hankovillage.ui.counter.ProjectListScreen
import com.konit.hankovillage.ui.pattern.PatternData
import com.konit.hankovillage.ui.pattern.PatternScreen
import com.konit.hankovillage.ui.profile.ProfileScreen
import com.konit.hankovillage.ui.profile.UserProfileData
import com.konit.hankovillage.ui.yarn.YarnData
import com.konit.hankovillage.ui.yarn.YarnScreen
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch

sealed class BottomNavItem(val title: String, val route: String) {
    object Home : BottomNavItem("단수카운터", "home")
    object Pattern : BottomNavItem("도안 보관", "pattern")
    object Community : BottomNavItem("커뮤니티", "community")
    object Profile : BottomNavItem("마이 페이지", "profile")
    object Yarn : BottomNavItem("실 보관소", "yarn")
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun MainScreen() {
    val navController = rememberNavController()
    val context = LocalContext.current
    val coroutineScope = rememberCoroutineScope()
    val apiService = remember { RetrofitInstance.getApiService(context) }

    var currentUserSession by remember { mutableStateOf<UserSession?>(null) }
    var isCheckingAutoLogin by remember { mutableStateOf(true) }
    var pendingSignupToken by remember { mutableStateOf<String?>(null) }
    var pendingSignupProvider by remember { mutableStateOf("kakao") }
    var showLoginAuthDialog by remember { mutableStateOf(false) }

    val navBackStackEntry by navController.currentBackStackEntryAsState()
    val currentRoute = navBackStackEntry?.destination?.route ?: BottomNavItem.Home.route

    val projectList = remember { mutableStateListOf<ProjectData>() }
    val yarnList = remember { mutableStateListOf<YarnData>() }
    val patternList = remember { mutableStateListOf<PatternData>() }

    val postList = remember {
        mutableStateListOf(
            PostData(
                id = 1L,
                title = "이번에 완성한 대바늘 꽈배기 니트 뽐냅니다!",
                category = CommunityCategory.SHOWOFF,
                authorName = currentUserSession?.profile?.nickname ?: "김뜨개",
                createdAt = "2026-10-10",
                content = "3주 동안 도안 보면서 열공해서 만들었어요! 생각보다 핏이 너무 예쁘게 나와서 만족스럽습니다.",
                likeCount = 12,
                comments = mutableListOf(
                    CommentData(101L, "뜨개장인", "와 너무 예뻐요! 어떤 실 쓰셨나요?", "2026-10-10 14:20"),
                    CommentData(
                        102L,
                        currentUserSession?.profile?.nickname ?: "김뜨개",
                        "메리노울 100g 4.0mm 바늘 썼습니다!",
                        "2026-10-10 14:35",
                        isMyComment = true
                    )
                ),
                isMyPost = true
            )
        )
    }

    var selectedProject by rememberSaveable(stateSaver = ProjectDataSaver) {
        mutableStateOf<ProjectData?>(null)
    }
    var counterDebounceJob by remember { mutableStateOf<Job?>(null) }
    var pendingCounterProject by remember { mutableStateOf<ProjectData?>(null) }

    // 미전송 단수 즉시 동기화 헬퍼 (화면 이탈, 뒤로가기, Composable 종료 공용)
    fun flushPendingCounterImmediately() {
        val unsaved = pendingCounterProject
        if (unsaved != null && currentUserSession != null) {
            counterDebounceJob?.cancel()
            pendingCounterProject = null
            CoroutineScope(Dispatchers.IO).launch {
                try {
                    apiService.updateProjectCounter(
                        projectId = unsaved.id,
                        request = ProjectCounterUpdateRequest(currentRow = unsaved.currentRows)
                    )
                    PendingCounterStorage.removePending(context, unsaved.id)
                } catch (_: Exception) {
                }
            }
        }
    }

    DisposableEffect(currentUserSession) {
        onDispose {
            flushPendingCounterImmediately()
        }
    }

    fun clearUserSessionData() {
        SessionManager.clearTokens(context)
        currentUserSession = null
        pendingSignupToken = null
        pendingSignupProvider = "kakao"
        counterDebounceJob?.cancel()
        pendingCounterProject = null

        projectList.clear()
        selectedProject = null
        yarnList.clear()
        patternList.clear()
        postList.clear()
        PendingCounterStorage.clearAll(context)
    }

    val appBgColor = Color(0xFFF7F4EB)
    val pointOrangeColor = Color(0xFFD36D33)

    val navigateToProfile = {
        navController.navigate(BottomNavItem.Profile.route) {
            popUpTo(navController.graph.startDestinationId) { saveState = true }
            launchSingleTop = true
            restoreState = true
        }
    }

    LaunchedEffect(Unit) {
        val savedRefresh = SessionManager.getRefreshToken(context)
        val savedUserId = SessionManager.getUserId(context)
        val savedNickname = SessionManager.getNickname(context)
        val savedProvider = SessionManager.getProvider(context)

        if (!savedRefresh.isNullOrEmpty() && !savedUserId.isNullOrEmpty()) {
            currentUserSession = UserSession(
                userId = savedUserId,
                provider = savedProvider,
                providerId = "",
                profile = UserProfileData(
                    nickname = savedNickname ?: "뜨개이웃"
                )
            )
        }
        isCheckingAutoLogin = false
    }

    LaunchedEffect(currentUserSession, isCheckingAutoLogin) {
        if (isCheckingAutoLogin) return@LaunchedEffect

        if (currentUserSession == null) {
            val savedGuestProjects = GuestProjectStorage.loadProjects(context)
            projectList.clear()
            projectList.addAll(savedGuestProjects)
            patternList.clear()
            return@LaunchedEffect
        }

        projectList.clear()
        patternList.clear()

        try {
            val response = apiService.getProjects()
            if (response.isSuccessful) {
                response.body()?.let { serverList ->
                    projectList.addAll(serverList)

                    // 강제 종료로 미전송된 로컬 큐가 있으면 복원 및 서버 재전송
                    val pendingMap = PendingCounterStorage.getAllPending(context)
                    if (pendingMap.isNotEmpty()) {
                        pendingMap.forEach { (projId, pendingRow) ->
                            val idx = projectList.indexOfFirst { it.id == projId }
                            if (idx != -1) {
                                projectList[idx] = projectList[idx].copy(currentRows = pendingRow)
                            }
                            try {
                                apiService.updateProjectCounter(
                                    projectId = projId,
                                    request = ProjectCounterUpdateRequest(currentRow = pendingRow)
                                )
                                PendingCounterStorage.removePending(context, projId)
                            } catch (_: Exception) {
                            }
                        }
                    }
                }
            } else {
                Toast.makeText(context, "프로젝트 불러오기 실패 (${response.code()})", Toast.LENGTH_SHORT).show()
            }

            val patternResponse = apiService.getPatterns(limit = 100)
            if (patternResponse.isSuccessful) {
                patternResponse.body()?.let { serverPatterns ->
                    patternList.addAll(serverPatterns)
                }
            } else {
                Toast.makeText(context, "도안 불러오기 실패 (${patternResponse.code()})", Toast.LENGTH_SHORT).show()
            }
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            Toast.makeText(context, "목록 불러오기 실패: ${e.message}", Toast.LENGTH_SHORT).show()
        }
    }

    LaunchedEffect(Unit) {
        SessionManager.sessionExpiredEvent.collect {
            clearUserSessionData()
            Toast.makeText(context, "로그인이 만료되었습니다. 다시 로그인해 주세요.", Toast.LENGTH_SHORT).show()
            navigateToProfile()
        }
    }

    if (isCheckingAutoLogin) {
        Surface(
            modifier = Modifier.fillMaxSize(),
            color = appBgColor
        ) {
            Box(contentAlignment = Alignment.Center) {
                CircularProgressIndicator(color = pointOrangeColor)
            }
        }
        return
    }

    Scaffold(
        containerColor = appBgColor,
        bottomBar = {
            NavigationBar(
                modifier = Modifier.fillMaxWidth(),
                containerColor = appBgColor,
                windowInsets = NavigationBarDefaults.windowInsets
            ) {
                val items = listOf(
                    BottomNavItem.Yarn,
                    BottomNavItem.Pattern,
                    BottomNavItem.Home,
                    BottomNavItem.Community,
                    BottomNavItem.Profile,
                )

                items.forEach { item ->
                    NavigationBarItem(
                        selected = currentRoute == item.route,
                        onClick = {
                            val isGuest = currentUserSession == null
                            if (isGuest && (item == BottomNavItem.Pattern || item == BottomNavItem.Yarn)) {
                                showLoginAuthDialog = true
                            } else {
                                navController.navigate(item.route) {
                                    popUpTo(navController.graph.startDestinationId) { saveState = true }
                                    launchSingleTop = true
                                    restoreState = true
                                }
                            }
                        },
                        label = { Text(item.title) },
                        icon = {
                            when (item) {
                                BottomNavItem.Home -> Icon(Icons.Default.Timer, contentDescription = "단수카운터")
                                BottomNavItem.Pattern -> Icon(Icons.Default.List, contentDescription = "도안 보관")
                                BottomNavItem.Community -> Icon(Icons.Default.Share, contentDescription = "커뮤니티")
                                BottomNavItem.Profile -> Icon(Icons.Default.Person, contentDescription = "프로필")
                                BottomNavItem.Yarn -> Icon(Icons.Default.ShoppingBag, contentDescription = "실 보관소")
                            }
                        },
                        colors = NavigationBarItemDefaults.colors(
                            selectedIconColor = pointOrangeColor,
                            selectedTextColor = pointOrangeColor,
                            indicatorColor = pointOrangeColor.copy(alpha = 0.15f),
                            unselectedIconColor = Color(0xFF4A3B32),
                            unselectedTextColor = Color(0xFF4A3B32)
                        )
                    )
                }
            }
        }
    ) { innerPadding ->
        NavHost(
            navController = navController,
            startDestination = BottomNavItem.Home.route,
            modifier = Modifier.padding(innerPadding)
        ) {
            composable(BottomNavItem.Yarn.route) {
                YarnScreen(
                    yarnList = yarnList,
                    projectList = projectList,
                    isLoggedIn = currentUserSession != null
                )
            }

            composable(BottomNavItem.Pattern.route) {
                PatternScreen(
                    patternList = patternList,
                    isLoggedIn = currentUserSession != null
                )
            }

            composable(BottomNavItem.Home.route) {
                val isLoggedIn = currentUserSession != null

                if (selectedProject == null) {
                    ProjectListScreen(
                        projectList = projectList,
                        yarnList = yarnList,
                        onAddProject = { newProject ->
                            if (isLoggedIn) {
                                coroutineScope.launch {
                                    try {
                                        val response = apiService.createProject(newProject)
                                        if (response.isSuccessful && response.body() != null) {
                                            projectList.add(0, response.body()!!)
                                        } else {
                                            Toast.makeText(context, "생성 실패 (${response.code()})", Toast.LENGTH_SHORT).show()
                                        }
                                    } catch (e: Exception) {
                                        Toast.makeText(context, "네트워크 오류: ${e.message}", Toast.LENGTH_SHORT).show()
                                    }
                                }
                            } else {
                                val guestProject = newProject.copy(id = System.currentTimeMillis())
                                projectList.add(0, guestProject)
                                GuestProjectStorage.saveProjects(context, projectList)
                            }
                        },
                        onDeleteProject = { projectToDelete ->
                            if (isLoggedIn) {
                                coroutineScope.launch {
                                    try {
                                        val response = apiService.deleteProject(projectToDelete.id)
                                        if (response.isSuccessful) {
                                            projectList.remove(projectToDelete)
                                        } else {
                                            Toast.makeText(context, "삭제 실패 (${response.code()})", Toast.LENGTH_SHORT).show()
                                        }
                                    } catch (e: Exception) {
                                        Toast.makeText(context, "네트워크 오류: ${e.message}", Toast.LENGTH_SHORT).show()
                                    }
                                }
                            } else {
                                projectList.remove(projectToDelete)
                                GuestProjectStorage.saveProjects(context, projectList)
                            }
                        },
                        onProjectSelect = { project -> selectedProject = project }
                    )
                } else {
                    val handleLeaveCounter = {
                        flushPendingCounterImmediately()
                        selectedProject = null
                    }
                    BackHandler {
                        handleLeaveCounter()
                    }
                    CounterScreen(
                        project = selectedProject!!,
                        yarnList = yarnList,
                        onBackClick = { handleLeaveCounter() },
                        onSaveProject = { savedProject ->
                            val index = projectList.indexOfFirst { it.id == savedProject.id }
                            if (index != -1) projectList[index] = savedProject
                            selectedProject = savedProject

                            if (currentUserSession != null) {
                                PendingCounterStorage.savePending(context, savedProject.id, savedProject.currentRows)

                                pendingCounterProject = savedProject
                                counterDebounceJob?.cancel()
                                counterDebounceJob = coroutineScope.launch {
                                    delay(300L)
                                    try {
                                        val response = apiService.updateProjectCounter(
                                            projectId = savedProject.id,
                                            request = ProjectCounterUpdateRequest(currentRow = savedProject.currentRows)
                                        )
                                        if (response.isSuccessful) {
                                            PendingCounterStorage.removePending(context, savedProject.id)
                                            pendingCounterProject = null
                                        } else {
                                            Toast.makeText(context, "단수 저장 실패 (${response.code()})", Toast.LENGTH_SHORT).show()
                                        }
                                    } catch (e: CancellationException) {
                                        throw e
                                    } catch (e: Exception) {
                                        if (!isActive || e.message == "Canceled") {
                                            return@launch
                                        }
                                        Log.e("CounterSync", "단수 저장 예외 발생: ${e.javaClass.simpleName}", e)
                                        Toast.makeText(context, "단수 저장 실패: ${e.message}", Toast.LENGTH_SHORT).show()
                                    }
                                }
                            } else {
                                GuestProjectStorage.saveProjects(context, projectList)
                            }
                        }
                    )
                }
            }

            composable(BottomNavItem.Community.route) {
                CommunityScreen(
                    postList = postList,
                    isLoggedIn = currentUserSession != null,
                    currentNickname = currentUserSession?.profile?.nickname ?: "익명",
                    onRequireLogin = {
                        navigateToProfile()
                    }
                )
            }

            composable(BottomNavItem.Profile.route) {
                val currentSession = currentUserSession
                if (currentSession == null) {
                    if (pendingSignupToken != null) {
                        SignupScreen(
                            signupToken = pendingSignupToken!!,
                            provider = pendingSignupProvider,
                            onSignupSuccess = { session ->
                                GuestProjectStorage.clearProjects(context)
                                SessionManager.saveUserInfo(
                                    context,
                                    session.userId,
                                    session.profile.nickname,
                                    session.provider
                                )
                                pendingSignupToken = null
                                currentUserSession = session
                            },
                            onCancelOrExpired = {
                                pendingSignupToken = null
                            }
                        )
                    } else {
                        LoginScreen(
                            onLoginSuccess = { session ->
                                GuestProjectStorage.clearProjects(context)
                                SessionManager.saveUserInfo(
                                    context,
                                    session.userId,
                                    session.profile.nickname,
                                    session.provider
                                )
                                currentUserSession = session
                            },
                            onGuestMode = {
                                navController.navigate(BottomNavItem.Home.route)
                            },
                            onSignupRequired = { signupToken, provider ->
                                pendingSignupToken = signupToken
                                pendingSignupProvider = provider
                            }
                        )
                    }
                } else {
                    ProfileScreen(
                        userProfile = currentSession.profile,
                        provider = currentSession.provider,
                        postList = postList,
                        patternList = patternList,
                        onUpdateProfile = { updatedProfile ->
                            currentUserSession?.let { session ->
                                SessionManager.saveUserInfo(
                                    context,
                                    session.userId,
                                    updatedProfile.nickname,
                                    session.provider
                                )
                            }
                            currentUserSession = currentUserSession?.copy(profile = updatedProfile)
                        },
                        onLogout = {
                            val refreshToken = SessionManager.getRefreshToken(context)
                            val provider = currentSession.provider

                            clearUserSessionData()
                            navController.navigate(BottomNavItem.Home.route)

                            if (provider == "kakao") {
                                UserApiClient.instance.logout { error ->
                                    if (error != null) {
                                        Log.e("KakaoAuth", "카카오 SDK 로그아웃 실패", error)
                                    }
                                }
                            } else if (provider == "google") {
                                coroutineScope.launch {
                                    try {
                                        CredentialManager.create(context)
                                            .clearCredentialState(ClearCredentialStateRequest())
                                    } catch (e: Exception) {
                                        Log.e("GoogleAuth", "구글 자격 증명 캐시 초기화 실패", e)
                                    }
                                }
                            }

                            if (!refreshToken.isNullOrEmpty()) {
                                coroutineScope.launch {
                                    try {
                                        apiService.logout(RefreshRequest(refreshToken))
                                    } catch (_: Exception) {
                                    }
                                }
                            }
                        },
                        onWithdrawSuccess = {
                            clearUserSessionData()
                            navigateToProfile()
                        }
                    )
                }
            }
        }
    }

    if (showLoginAuthDialog) {
        AlertDialog(
            onDismissRequest = { showLoginAuthDialog = false },
            title = { Text("로그인 필요", fontWeight = FontWeight.Bold) },
            text = { Text("도안 보관소와 실 보관소는 로그인 후 이용할 수 있습니다. 로그인하시겠습니까?") },
            confirmButton = {
                Button(
                    onClick = {
                        showLoginAuthDialog = false
                        navigateToProfile()
                    },
                    colors = ButtonDefaults.buttonColors(containerColor = pointOrangeColor)
                ) {
                    Text("로그인하러 가기", color = Color.White)
                }
            },
            dismissButton = {
                TextButton(onClick = { showLoginAuthDialog = false }) {
                    Text("취소", color = Color.Gray)
                }
            }
        )
    }
}